"""deskcore/store.py — deskcore 独有的查询形状。

设计取舍: 能复用的一律调 ``db.*``（``get_service_client`` / ``get_project`` /
``list_example_items`` / ``set_item_example_label`` / ``upsert_memory`` …），
本模块只放 db.py 里**没有的查询形状**:

  · 按 project 读【全团队共享】的规则 —— db.get_confirmed_memories 是按 user_id
    过滤的(Streamlit 单用户视角), 而 deskcore 的口径是「项目规则团队共享」。
  · 带 embedding 的正负例 —— db.list_example_items 只返回 {title, body}, 相关性
    选取需要向量。
  · 四张新表(发牌台账 / 成稿指纹 / 个人调校笔记 / 手动精修 diff)的读写。

为什么不直接往 db.py 加: R-020 已经把 db.py(3376 行) / memory.py / app.py 标为
「改动成本高的巨型文件」, 再往里塞只会更糟。这里是新增能力, 单独一个薄模块。
"""

from __future__ import annotations

import json
import logging
import re
import time
import traceback
import unicodedata
from datetime import datetime, timedelta, timezone

import db

from . import clientmark, vocab
from .context import CARD_FIT

logger = logging.getLogger("deskcore.store")


def rpc_missing(exc: Exception) -> bool:
    """这个异常是不是"**RPC** 还没部署"?

    判据从 commit_fingerprints_atomic 里提出来共用: 迁移没跑时降级、其余错误
    (权限 / 参数 / 库故障)必须原样上抛。把两者混为一谈会让真故障被当成
    "没迁移"静默降级 —— 那正是审计一直在追的那类问题。

    ⚠️ **只管函数, 不管表。** PostgREST 对"表不存在"回的是 ``PGRST205``
    ("Could not find the table ... in the schema cache"), 三个条件一个都不沾 ——
    所以这个函数对缺表返 False, 那是**对的**: 运行期某张表突然没了不该被当成
    "没跑迁移"然后降级, 那是真故障。要判"这个 schema 对象在不在"用
    ``schema_object_missing``。(2026-08-26 对着真 PostgREST 实测的错误形态,
    不是照记忆写的; codex review · #63)
    """
    msg = str(exc).lower()
    return ("could not find the function" in msg
            or "does not exist" in msg
            or "pgrst202" in msg)


def schema_object_missing(exc: Exception) -> bool:
    """这个异常是不是"**任何一种** schema 对象还没建"(表 / 列 / 函数)?

    比 ``rpc_missing`` 宽, 多认两个 PostgREST 的 schema-cache 码:

      · ``PGRST205`` —— 表不存在("Could not find the table ... in the schema cache")
      · ``PGRST204`` —— **写**路径上的列不存在("Could not find the '...' column ...")
        (读路径上的列不存在是 PG 自己的 ``42703 column ... does not exist``,
         已经被 rpc_missing 那句 "does not exist" 覆盖了)

    ⚠️ **只给部署自检 (core.migration_state) 用, 别拿去做运行期降级判据。**
    两者要的东西不同: 自检问的是"这个对象在不在", 运行期问的是"要不要降级"。
    运行期把缺表也当成"没跑迁移"就会把真故障静默吞掉。
    """
    return rpc_missing(exc) or any(
        code in str(exc).lower() for code in ("pgrst205", "pgrst204"))


def table_permission_denied(exc: Exception) -> bool:
    """这个异常是不是"**表建出来了, 但没授权**"?

    2026-08-26 首次真部署踩的形态。``migrations/001_deskcore.sql`` 建了四张表
    却只给两个**函数**发了 EXECUTE, 表本身一行 GRANT 都没有, 于是 deskcore 除
    ``list_projects`` 外每个工具都挂在::

        42501 permission denied for table draft_fingerprints

    坑在于 ``service_role`` **绕过 RLS 但不绕过表级 GRANT** —— 两套独立机制。
    它在 public schema 下看着无所不能, 靠的是 Supabase 给 public 配的 default
    privileges; ``autowriter`` 是本仓自建 schema, 没有这份默认授权。

    ⚠️ **只认表 / 关系, 不认函数。** ``permission denied for function`` 是另一
    回事(EXECUTE 没发, 或者调用方角色不对), 补救的 SQL 也不是同一条 —— 把它
    一起认进来, doctor 就会指挥人去跑 007, 而 007 一行函数权限都不管。同样地
    **不匹配裸 ``42501``**: 函数那条也是 42501。

    ⚠️ 与 ``schema_object_missing`` 一样, **只给部署自检用**。运行期把"没权限"
    当成可降级的情况, 就等于把一个配错的库伪装成一个功能少一点的库。
    """
    msg = str(exc).lower()
    return ("permission denied for table" in msg
            or "permission denied for relation" in msg)


def client():
    """service_role client（已带 ClientOptions(schema='autowriter')）。

    deskcore 绕 RLS 是必须的: 「项目规则团队共享」这条口径要求跨 owner 读规则,
    RLS 的 user_id = auth.uid() 做不到。隔离口径改由服务端自己执行 ——
    共享层按 project_id 读全量, 个人层显式带 user_id 过滤。
    """
    return db.get_service_client()


def iso_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── 项目 ──────────────────────────────────────────────────────────────────

def project_row(sb, project_id: str) -> dict | None:
    """项目整行; 不存在返回 None。

    ⚠️ 刻意不用 ``db.get_project`` —— 它用 ``.single()``, PostgREST 在 0 行时回
    406, postgrest-py 把它抛成 APIError。也就是说 ``db.get_project`` 【从不返回
    None】, 调用方那句 ``if project is None: raise ValueError("project not
    found")`` 是死代码, 传错 project_id 拿到的是一条看不懂的 406 报错。归属校验
    要区分"项目不存在"(可能只是 id 抄错)和"项目不是你的", 所以这里换成 limit(1)。
    """
    res = (sb.table("projects").select("*")
             .eq("id", project_id).limit(1).execute())
    rows = res.data or []
    return rows[0] if rows else None


def set_project_default_params(sb, project_id: str, params_json: str) -> dict | None:
    """整列写回 ``projects.default_params``(调用方先读、合并、校验)。

    ⚠️ 只能在 ``core.params_write_lock`` 里调, 而且合并的必须是**拿到锁之后**读的那一份: 整列写回, 拿旧的一份合并会把别人刚改的
    键盖掉(2026-12-22 起七个写入方都这样, 那里写了还有哪几种情况挡不住; tests/test_params_write_lock.py 扫着新加的调用)。

    传进来的是 **JSON 字符串**: 生产库这一列 80 行全是字符串形状(db.create_project 用 json.dumps 写), 同一列混两种
    形状的话, 读它的地方(isolation.markers、delivery.parse_params)都得一直两头兼容下去。
    """
    res = sb.table("projects").update({"default_params": params_json}).eq("id", project_id).execute()
    rows = getattr(res, "data", None) or []
    return rows[0] if rows else None


def list_all_projects(sb, *, owner_id: str) -> list[dict]:
    """``owner_id`` 名下的项目。

    ⚠️ 这里【曾经不按 owner 过滤】, 理由写的是"deskcore 要让任何人都能打开任何
    项目(规则共享)"。审计 COR-015 指出那个选择的代价: 整套隔离就只剩 key 这一层,
    而 key 这一层有 ROB-003(配错就全开)。归属口径已按 ``projects.owner_id`` 定下来
    (与 db.py:224 那条 RLS policy `owner_id = auth.uid()` 同一判据)——
    deskcore 持 service_role 绕过 RLS, 就得自己把同一条谓词执行一遍。

    参数写成**关键字必填**是故意的: 将来若改成团队共享, 改的是
    ``core.assert_project_access`` 一处; 而任何人想在这里"顺手去掉过滤",
    都得先改签名, 改不动就不会不小心改回去。

    ⚠️ 必须翻页。原来是裸 select 无 limit —— PostgREST 的 db-max-rows(默认
    1000)会**静默截断**: 越过 1000 个项目之后, 后面的项目在模型眼里【根本不存在】,
    且没有任何提示(审计 COR-005 同款, 判据同样是空页收工 + offset 按实收行数前进)。
    ``name`` 有重名, 排序必须带 ``id`` 做次级键, 否则翻页会漏行也会重复行。

    带 ``default_params``(2026-10-30): 归档标记 ``"archived": true`` 在里面(core.project_archived), list_projects
    据此把不用的项目藏起来。这一列存的是 JSON 字符串, 库里没法按它过滤, 只能取回来在 Python 里判。
    """
    return _paged(lambda off, lim: (
        sb.table("projects")
          .select("id, name, brand, owner_id, default_params")
          .eq("owner_id", owner_id)
          .order("name").order("id")
          .range(off, off + lim - 1)
    ))


def isolation_projects(sb, *, owner_id: str) -> list[dict]:
    """Only the caller's projects; dedicated terms live in existing default_params.isolation_terms."""
    return _paged(lambda off, lim: sb.table("projects").select("id,name,brand,owner_id,default_params")
                  .eq("owner_id", owner_id).order("id").range(off, off + lim - 1))


def isolation_fingerprints(sb, project_id: str, model: str) -> list[dict]:
    """Bounded recent title-vector sample, same model only; these are advisory signals."""
    rows = (sb.table("draft_fingerprints")
            .select("version_id,title_embedding,embedding_model")
            .eq("project_id", project_id).eq("embedding_model", model)
            .order("created_at", desc=True).order("id", desc=True).limit(40).execute()).data or []
    return [{**r, "title_embedding": db._parse_pgvector(r.get("title_embedding"))} for r in rows]


def projects_with_exact_name(sb, *, owner_id: str, name: str) -> list[dict]:
    """同 owner 下**名字相同**的项目 —— 大小写与首尾空格都不算差异。

    ⚠️ 只按 owner 查, 不查全库: 别人的项目叫什么跟这次建重不重没关系, 而把
    全库项目名暴露给调用方正是审计 COR-015 堵掉的那个洞。

    ⚠️ 判据从服务端的 ``.eq("name", name)`` 挪到了这里, 因为那个写法**漏得很
    安静**: PG 的 ``=`` 对文本大小写敏感, 于是先建 ``"Spx"`` 再建
    ``"spx"`` 会判成两个不同的项目, ``created=True``, 库里两行, 不报错。
    两个同名项目 = 两套互不可见的历史库, ``check_drafts`` 按 project_id 比,
    从此对这个方向永久失效。库里也没有唯一索引兜底(见下)。

    为什么把比对放 Python 而不是用 ``.ilike``:
      · ``ilike`` 要自己转义 ``% _ \\``, 转义写错的表现是"匹配不到"——又是一个
        安静的漏法, 而它正是本函数要堵的那类。
      · 首尾空格 ``ilike`` 也管不了(库里存着 ``"TUGE "`` 时), 还是要 Python 复核,
        那就只保留一处判据。
      · 单个 owner 的项目是**几十条**量级(现网最多 29), 全取回来的代价可以忽略。
        真长到几百上千再回头做服务端过滤 —— 那时 ``_paged`` 已经在了。

    ⚠️ 这仍然是 check-then-insert, **不是原子的**: 两次并发调用会各自查空、各自
    建成。库上没有 ``UNIQUE (owner_id, lower(btrim(name)))``, 与 docs/deskcore.md
    §2.3-D「并发正确性交给数据库」的纪律相反。加索引要一次迁移, 且得先处理存量
    可能已有的重名行, 单独做 —— 记在 runbook 待办里。
    """
    want = (name or "").strip().casefold()
    if not want:
        return []
    # default_params: create_project 要知道撞上的是不是标成暂时不用的项目(core.project_archived, 2026-10-30 复审)
    rows = _paged(lambda off, lim: (
        sb.table("projects")
          .select("id, name, brand, default_params")
          .eq("owner_id", owner_id)
          .order("id")
          .range(off, off + lim - 1)
    ))
    return [r for r in rows
            if (r.get("name") or "").strip().casefold() == want]


def projects_with_brand(sb, *, owner_id: str, brand: str) -> list[dict]:
    """同 owner 下同品牌的项目 —— 建项目时用来提示"这个品已经有几个方向了"。

    ⚠️ 刻意**不用** ``.or_()`` 把它和上面那个合成一次查询: 测试假件把
    ``.or_()`` 当无操作处理(见 tests/fakes.py), 合起来写会让撞名检查在测试里
    永远"通过"而实际没过滤 —— 又是一次"绿灯是假的"。两次查询便宜得多。
    """
    if not (brand or "").strip():
        return []
    # default_params: 兄弟项目里标成暂时不用的要标出来(core.project_archived, 2026-10-30 复审)
    return _paged(lambda off, lim: (
        sb.table("projects")
          .select("id, name, brand, default_params")
          .eq("owner_id", owner_id)
          .eq("brand", brand)
          .order("name").order("id")
          .range(off, off + lim - 1)
    ))


# ── 规则(团队共享层 + 写手个人层) ───────────────────────────────────────────

RULE_LAYERS = ("team", "personal")


def row_layer(row: dict | None) -> str:
    """一条规则行属于哪一层: 'team'(默认/存量) 或 'personal'。缺列或为 NULL 一律按 'team'。"""
    raw = str((row or {}).get("layer") or "team").strip().lower()
    return raw if raw in RULE_LAYERS else "team"


def _memory_layer_column_missing(exc: Exception) -> bool:
    """memories.layer 列还没建(migrations/027 没跑)时的读路径识别。"""
    msg = str(exc).lower()
    return "layer" in msg and ("does not exist" in msg or "42703" in msg or "pgrst204" in msg)


def _row_visible_to_writer(row: dict, *, user_id: str | None) -> bool:
    """团队规则全员可见; 个人规则仅写手本人可见。
    user_id=None(只读团队层, 如未带身份的后台或旧 v2 链接)时只放行 team 层。"""
    if row_layer(row) != "personal":
        return True
    return bool(user_id) and str(row.get("user_id") or "") == str(user_id)


def _dedup_rows_by_id(rows: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for r in rows:
        rid = str(r.get("id") or "")
        if rid:
            if rid in seen:
                continue
            seen.add(rid)
        out.append(r)
    return out


def shared_memories(sb, project_id: str,
                    user_id: str | None = None, *,
                    team_id: str | None = None,
                    rule_kinds: tuple[str, ...] | None = None,
                    vectors: bool = True,
                    stop=None) -> tuple[list[dict], list[dict]]:
    """项目的 confirmed 规则(团队共享层 + 当前写手的个人层)。

    返回 (hard, soft)。muted_until 未到期的过滤掉(用户临时静音一条规则而不删)。
    同时带上 scope='global' 的通用规则(团队全局 + 本人个人全局)。

    ``vectors=False``(2026-10-20): 规则编译(core.compile_rules)和 check_rules 要的是**同一个池子**的全部规则, 但用不着
    向量 —— 不取 embedding 列, 每次省下几百 KB。

    ``rule_kinds``(2026-10-20): score_drafts 的代码查规则(deskcore/rulecheck.py)只要带 check 的那几行, 和简报
    取**同一个池子**(retire / mute 之后代码检查跟着停; 方向闸由调用方再过一遍, 同简报), 但不要向量 —— 那是每次存档
    都多拉几百 KB(一条 768 维)。
    给了就在服务端按 rule_kind 收窄、不取 embedding; 生产库目前一条带 check 的都没有, 这次查询几乎是空的。

    ``stop``(「本项目的规定」那一页用, 2026-12-09): 每翻一页之前问一句, 到点了抛 TimeoutError(见 _halt), 不再发下一页、
    也不再去读 global 那一份。简报、编译、查稿都不传, 照旧读全。

    ⚠️ 【故意不吞异常】。这里读的是项目的强制合规规则(禁词/必含话术/绝对不能
    提的内容)。查询失败若降级成空列表, build_writing_brief 会返回一个 p0 为空、
    却没有任何错误标记的正常简报 —— 调用方照常开写, 而这一批稿子【不带任何
    硬约束】。那正是这个服务存在的意义所在, 也是最坏的失败模式: 不报错、
    看起来一切正常、产出的却是违规内容。宁可整个 open_project 报错。
    """
    effective_team = team_id or user_id
    # ⚠️ 判据必须和 db._is_rule_memory 一致: memory_type IS NULL(老行) 或
    # 'rule'。原来写的是 `neq('session')` —— 那只排掉了 session, 于是
    # memory_type='note' 的行会被当成规则按 severity 塞进 P0/P1。note 不是
    # 写作规则, autowriter 自己的 db.get_confirmed_memories 一直是按
    # _is_rule_memory 过的。服务端先用 or_ 收窄, 拉回来再用 db._is_rule_memory
    # 复核一遍 —— 判据只有一个定义, 以后新增 memory_type 也不会漏。
    # (codex review round-5 P2)
    # ⚠️ 必须翻页。原来是裸 `.execute()` 无 range —— PostgREST 的 db-max-rows
    # (Supabase 默认 1000)会【静默钳短】: 越过 1000 条之后的规则在模型眼里
    # 【根本不存在】, 且没有任何提示。这条路径读的是**强制合规规则**, 被截掉
    # 的那几条不会报错, 只会让这一批稿子少守几条硬约束 —— 与本函数开头那段
    # "宁可报错也不能返回空 p0" 是同一个失败模式的另一半, 堵一半等于没堵。
    # (审计 COR-005/006/008 同款; _paged 的终止判据是空页而不是短页, 见它的
    # docstring —— 服务端钳短时每一页都是短页。)
    #
    # ``build`` 必须每次从 sb.table(...) 重新构造: postgrest-py 复用同一个
    # builder 时 .range() 的偏移会叠加。所以这里收的是**建查询的函数**,
    # 不是建好的查询。
    def _rows(build):
        rows = _paged(lambda off, lim: (
            build().eq("status", "confirmed")
                   .or_("memory_type.is.null,memory_type.eq.rule")
                   .order("created_at").order("id")
                   .range(off, off + lim - 1)
        ), stop=stop)
        return [r for r in rows if db._is_rule_memory(r)]

    # embedding: 给 memory.filter_soft_by_relevance 用。
    # ⚠️ R-034 —— PostgREST 把 pgvector 列当【字符串】回, 直接喂
    # dedup.cosine_similarity 会静默得 0.0, 于是【每一条】soft 规则都低于阈值
    # 被滤掉。必须过 db._parse_pgvector(autowriter 自己的 list_memories:1901-1906
    # 就是这么做的)。这个坑不修比不加相关性过滤更糟。
    # ⚠️ ``applicability`` 必须在这个列表里。它是【方向档】(产品向 / 流量向)
    # 的载体, core.filter_by_applicability 靠它决定一条 soft 规则要不要进这一
    # 份简报。漏掉这一列不会报错 —— 只会让每条规则的 applicability 恒为 None,
    # 于是方向过滤【永远不生效】而调用方看到的一切都正常。
    # (这正是 tests/fakes.py 的 select() 从前不做列投影时验不出来的那类 bug,
    #  test_applicability_gate.py 里有一条专门盯着这个列名。)
    base_cols = ("id, content, severity, scope, rule_kind, rule_payload, "
                 "muted_until, user_id, memory_type, created_at, frequency, "
                 "applicability" + ("" if (rule_kinds or not vectors) else ", embedding"))

    def _fetch(with_layer: bool) -> tuple[list[dict], list[dict]]:
        cols = base_cols + (", layer" if with_layer else "")

        def _base():
            q = sb.table("memories").select(cols)
            return q.in_("rule_kind", list(rule_kinds)) if rule_kinds else q

        proj_raw = _rows(lambda: _base().eq("project_id", project_id).eq("scope", "project"))
        proj = [m for m in proj_raw if _row_visible_to_writer(m, user_id=user_id)]

        glob: list[dict] = []
        if effective_team and user_id and str(effective_team) != str(user_id):
            team_g = [m for m in _rows(lambda: _base().eq("scope", "global").eq("user_id", effective_team))
                      if row_layer(m) == "team"]
            own_g = [m for m in _rows(lambda: _base().eq("scope", "global").eq("user_id", user_id))
                     if row_layer(m) == "personal"]
            glob = _dedup_rows_by_id(team_g + own_g)
        elif user_id:
            glob = _rows(lambda: _base().eq("scope", "global").eq("user_id", user_id))
        elif effective_team:
            glob = [m for m in _rows(lambda: _base().eq("scope", "global").eq("user_id", effective_team))
                    if row_layer(m) == "team"]
        return glob, proj

    try:
        glob, proj = _fetch(True)
    except Exception as exc:
        if not _memory_layer_column_missing(exc):
            raise
        glob, proj = _fetch(False)

    # ⚠️ 静音判定必须复用 db.is_memory_muted_now, 不能在这里自己写一份
    # (审计 COR-007)。本地那版直接 datetime.fromisoformat 后与 aware now 比较,
    # 遇到两类真实数据会抛 TypeError/ValueError 被 except 吞掉 → 返回 True →
    # 【被静音的规则照常注入 P0/P1】:
    #   · muted_until 存成 naive ISO(无时区后缀)  → naive < aware 抛 TypeError
    #   · 某些 PG client 回 7 位微秒               → fromisoformat 只吃 6 位
    # db.is_memory_muted_now(:2819-2856) 正是为这两种输入写的, 它把 naive 按
    # UTC 解释、截掉多余微秒, 并在解析失败时保守返回"未静音"。判据只留一处。
    rows = [
        m for m in _dedup_rows_by_id(glob + proj)
        if not db.is_memory_muted_now(m.get("muted_until"))
        and (m.get("content") or "").strip()
    ]
    for r in rows:
        r["layer"] = row_layer(r)
        if "embedding" in r:
            r["embedding"] = db._parse_pgvector(r.get("embedding"))   # R-034, 见上
    hard = [m for m in rows if (m.get("severity") or "soft").lower() == "hard"]
    soft = [m for m in rows if (m.get("severity") or "soft").lower() != "hard"]
    if effective_team and user_id and str(effective_team) != str(user_id):
        soft = _without_turned_off(sb, project_id, user_id, soft, stop=stop)
    return hard, soft


def _without_turned_off(sb, project_id, user_id, soft: list[dict], *, stop=None) -> list[dict]:
    """去掉这位写手在这个项目上只对自己关掉的团队规则(§3.69)。只管别人名下的软规则: 硬约束关不掉, 自己的有自己的开关。
    读不到就一条不去掉: 多带几条建议, 比整份简报出不来好。"""
    from . import sharing, styleprefs                   # 它们要用这个模块
    if not any(sharing.others_advice(m, user_id) for m in soft):
        return soft
    _halt(stop)
    try:
        off = styleprefs.load(sb, project_id, user_id)[0]["off"]
    except Exception as exc:                            # noqa: BLE001 — 报错原文不进日志
        logger.warning("turned-off rules unreadable, keeping them all (%s, project=%s)", type(exc).__name__, str(project_id)[:8])
        return soft
    return [m for m in soft if str(m.get("id")) not in off or not sharing.others_advice(m, user_id)]


def rule_counts_bulk(sb, project_ids: list[str], *, user_id: str | None = None) -> dict[str, tuple[int, int]]:
    """一次查全部项目的规则条数, 返回 ``{project_id: (hard, soft)}``(审计 SUP-004)。

    list_projects 原来是每个项目调一次 shared_memories —— 40 个项目就是 40 次
    往返, 而这是模型最常调的第一个工具。更亏的是: 它只用了 ``len(hard)`` /
    ``len(soft)`` 两个数字, 却把每条规则的 **768 维 embedding** 一起拉了回来。

    判据与 shared_memories 完全一致(``db._is_rule_memory`` + ``muted_until``
    + 非空 content + 层级可见性), 只是不取 embedding、也不取 global scope。

    两层都不能省:
      · **按 id 分块**(``db._in_chunks``) —— 一次把几百个 UUID 塞进 ``.in_()``
        会生成 10KB+ 的查询串, 网关直接 414, 而 list_projects 是模型开工调的
        第一个工具(codex review 2026-08-24; db.py 里其它批量读早就这么做了)。
      · **翻页**(``_paged``) —— 所有项目的规则加起来很容易越过 PostgREST 的
        db-max-rows, 静默截断的话计数会偏小而没有任何提示(审计 COR-005 同款)。
    """
    out: dict[str, tuple[int, int]] = {pid: (0, 0) for pid in project_ids}
    if not project_ids:
        return out
    cols_with_layer = "id, project_id, severity, muted_until, memory_type, content, user_id, layer"
    cols_legacy = "id, project_id, severity, muted_until, memory_type, content, user_id"

    def _query(cols: str) -> list[dict]:
        collected: list[dict] = []
        for chunk in db._in_chunks(list(project_ids)):
            collected += _paged(lambda off, lim, _c=chunk: (
                sb.table("memories").select(cols)
                  .in_("project_id", _c)
                  .eq("scope", "project").eq("status", "confirmed")
                  .or_("memory_type.is.null,memory_type.eq.rule")
                  .order("id")
                  .range(off, off + lim - 1)
            ))
        return collected

    try:
        rows = _query(cols_with_layer)
    except Exception as exc:
        if not _memory_layer_column_missing(exc):
            raise
        rows = _query(cols_legacy)

    for r in rows:
        if not db._is_rule_memory(r):
            continue
        if not _row_visible_to_writer(r, user_id=user_id):
            continue
        if db.is_memory_muted_now(r.get("muted_until")):
            continue
        if not (r.get("content") or "").strip():
            continue
        pid = str(r.get("project_id") or "")
        if pid not in out:
            continue
        hard, soft = out[pid]
        if (r.get("severity") or "soft").lower() == "hard":
            out[pid] = (hard + 1, soft)
        else:
            out[pid] = (hard, soft + 1)
    return out


# ── 规则台账(给写手自己看 / 自己改) ───────────────────────────────────────
#
# shared_memories 是【注入路径】: 只要 confirmed、未静音的, 因为它喂的是简报。
# 下面这几个是【管理路径】: 要把 candidate(试用档)和被静音的也一起端出来,
# 否则写手在 WorkBuddy 里根本看不见自己库里还有什么、哪条被自己关掉了 ——
# 看不见就只能回来找运维, 那正是这套东西要消灭的环节。

# source_feedback(2026-12-02): record_rule 存用户原话的那一列(基线里就有), 台账和「本项目的规定」那一页带出来。
_LEDGER_COLS_LEGACY = ("id, content, severity, scope, project_id, status, "
                       "muted_until, user_id, memory_type, created_at, frequency, "
                       "applicability, rule_kind, rule_payload, source_feedback")
_LEDGER_COLS = _LEDGER_COLS_LEGACY + ", layer"


def rules_ledger(sb, *, user_id: str, project_id: str | None = None,
                 team_id: str | None = None) -> list[dict]:
    """一个人可见的全部规则: 团队全局规则 + 本人个人全局规则 + (可选)某项目的团队规则与本人个人规则。

    ⚠️ **不过滤 status, 也不过滤 muted_until** —— 见上面那段。过滤了就等于
    "试用档的规则对写手不可见", 而试用档正是要他们去裁决的那一档。

    ⚠️ 个人层规则只返 ``user_id`` 本人的, 绝不露出同团队其他写手的个人规则;
    global 一路也严格按 ``team_id``(仅 team 层) 与 ``user_id``(仅 personal 层) 分开查。
    """
    effective_team = team_id or user_id

    def _fetch(cols: str) -> list[dict]:
        def _rows(build):
            rows = _paged(lambda off, lim: (
                build().or_("memory_type.is.null,memory_type.eq.rule")
                       .order("created_at").order("id")
                       .range(off, off + lim - 1)))
            return [r for r in rows if db._is_rule_memory(r)]

        out: list[dict] = []
        if effective_team and str(effective_team) != str(user_id):
            out += [r for r in _rows(lambda: sb.table("memories").select(cols)
                                     .eq("scope", "global").eq("user_id", effective_team))
                    if row_layer(r) == "team"]
            out += [r for r in _rows(lambda: sb.table("memories").select(cols)
                                     .eq("scope", "global").eq("user_id", user_id))
                    if row_layer(r) == "personal"]
        else:
            out += _rows(lambda: sb.table("memories").select(cols)
                                   .eq("scope", "global").eq("user_id", user_id))
        if project_id:
            proj = _rows(lambda: sb.table("memories").select(cols)
                                   .eq("scope", "project").eq("project_id", project_id))
            out += [r for r in proj if _row_visible_to_writer(r, user_id=user_id)]
        return out

    try:
        out = _fetch(_LEDGER_COLS)
    except Exception as exc:
        if not _memory_layer_column_missing(exc):
            raise
        out = _fetch(_LEDGER_COLS_LEGACY)

    cleaned = []
    for r in _dedup_rows_by_id(out):
        if not (r.get("content") or "").strip():
            continue
        r["layer"] = row_layer(r)
        cleaned.append(r)
    return cleaned


def _count_missing_embedding(build) -> int:
    """跑一次 ``count='exact'`` 的计数。**失败上抛**, 不返回 0。

    ⚠️ "查不出来"和"一条都不缺"绝不能长成同一个值。补向量的完成判据就是
    这个数归零 —— 把超时/权限/schema 错误吞成 0, 调用方会看到一个
    「remaining: 0」然后收工, 而库里还缺着一堆。(codex review · PR #74)
    """
    res = build().is_("embedding", "null").limit(1).execute()
    return int(getattr(res, "count", 0) or 0)


def _rules_missing_q(sb):
    return (sb.table("memories").select("id", count="exact")
              .or_("memory_type.is.null,memory_type.eq.rule"))


def count_rules_missing_embedding(sb, *, user_id: str,
                                  project_id: str | None = None,
                                  team_id: str | None = None,
                                  layer: str | None = None) -> int | None:
    """**台账口径**: 可见的全局规则(团队+个人) + 这个项目的可见规则(团队+个人), 有多少缺向量。

    查不出来返回 ``None``(不是 0) —— 台账少显示一个数字无所谓, 但不能让
    调用方把"查不出来"当成"补齐了"。

    ``layer``(只在多写手时有意义, ROC1.0 审查): ``"personal"`` 只数个人层(调用者自己名下, 他自己调 reembed_my_rules
    补得了), ``"team"`` 只数团队层(只有团队规则管理员补得了); 不给 = 两层合计(原口径)。单写手没有分层, 忽略它。
    老库没有 layer 列时这些行都挂在团队身份下: 个人层记 0, 团队层记全部。

    ⚠️ 用 ``count='exact'`` 单独查, **不要**把 ``embedding`` 加进
    ``_LEDGER_COLS`` 顺手数 —— 那是 768 维浮点数组, 为了数个数把它们全拉
    回来是纯浪费(``rule_counts_bulk`` 的注释里记着同一个教训)。
    """
    effective_team = team_id or user_id
    multi = bool(effective_team and str(effective_team) != str(user_id))
    try:
        if not multi:
            total = _count_missing_embedding(
                lambda: _rules_missing_q(sb).eq("scope", "global").eq("user_id", user_id))
            if project_id:
                total += _count_missing_embedding(
                    lambda: _rules_missing_q(sb).eq("scope", "project")
                                                .eq("project_id", project_id))
            return total
        want_team, want_personal = layer in (None, "team"), layer in (None, "personal")
        try:
            total = 0
            if want_team:
                total += _count_missing_embedding(
                    lambda: _rules_missing_q(sb).eq("scope", "global")
                                                .eq("user_id", effective_team).eq("layer", "team"))
            if want_personal:
                total += _count_missing_embedding(
                    lambda: _rules_missing_q(sb).eq("scope", "global")
                                                .eq("user_id", user_id).eq("layer", "personal"))
            if project_id:
                if want_team:
                    total += _count_missing_embedding(
                        lambda: _rules_missing_q(sb).eq("scope", "project")
                                                    .eq("project_id", project_id).eq("layer", "team"))
                if want_personal:
                    total += _count_missing_embedding(
                        lambda: _rules_missing_q(sb).eq("scope", "project")
                                                    .eq("project_id", project_id)
                                                    .eq("layer", "personal").eq("user_id", user_id))
            return total
        except Exception as exc:
            if not _memory_layer_column_missing(exc):
                raise
            if not want_team:
                return 0
            total = _count_missing_embedding(
                lambda: _rules_missing_q(sb).eq("scope", "global").eq("user_id", effective_team))
            if project_id:
                total += _count_missing_embedding(
                    lambda: _rules_missing_q(sb).eq("scope", "project")
                                                .eq("project_id", project_id))
            return total
    except Exception:
        logger.warning("数缺向量规则失败(台账口径)", exc_info=True)
        return None


def count_own_rules_missing_embedding(sb, *, user_id: str) -> int:
    """**补算口径**: 这个人名下**所有** scope 的规则里, 还有多少缺向量。

    ⚠️ 必须和 ``db.backfill_memory_embeddings`` 处理的集合**完全一致** ——
    它只按 ``user_id`` 过滤, 不分 scope。用台账口径(global + 单个项目)去数
    会漏掉这个人在**别的项目**里的项目规则, 于是补算工具会在第一批之后就
    报 ``remaining: 0`` 让人收工, 而那些规则一直没有向量。
    (codex review · PR #74 · P1)

    失败上抛 —— 见 ``_count_missing_embedding``。
    """
    return _count_missing_embedding(
        lambda: _rules_missing_q(sb).eq("user_id", user_id))


def memory_row(sb, memory_id: str) -> dict | None:
    """按 id 取一条规则 —— 给改状态之前的**归属与层级校验**用。

    只取校验和回报需要的列, 不取 embedding(768 维, 白花流量)。
    """
    cols_legacy = ("id, scope, project_id, user_id, content, severity, "
                   "status, muted_until, applicability, memory_type")
    try:
        res = (sb.table("memories")
                 .select(cols_legacy + ", layer")
                 .eq("id", memory_id).limit(1).execute())
    except Exception as exc:
        if not _memory_layer_column_missing(exc):
            raise
        res = (sb.table("memories")
                 .select(cols_legacy)
                 .eq("id", memory_id).limit(1).execute())
    rows = getattr(res, "data", None) or []
    if not rows:
        return None
    row = dict(rows[0])
    row["layer"] = row_layer(row)
    return row


def set_memory_check(sb, memory_id: str, rule_kind: str, rule_payload: dict | None) -> dict | None:
    """给一条规则挂上 / 换掉代码检查(``rule_kind`` / ``rule_payload``, 2026-10-20)。返回改完之后**库里的**那一行。

    不并进 update_memory_fields: 那个入口的白名单是"只改状态", check 是规则的一部分, 只由 record_rule 在校验过
    (rulecheck.normalize_check)之后写。db.upsert_memory 也收这两列, 但只在**新建**时写 —— 已有的规则再记一次
    带上 check 的话会被它静默丢掉, 所以这里单独写一次(同 applicability)。
    """
    res = (sb.table("memories").update({"rule_kind": rule_kind, "rule_payload": rule_payload})
             .eq("id", memory_id).execute())
    rows = getattr(res, "data", None) or []
    if rows:
        return rows[0]
    got = (sb.table("memories").select("id, rule_kind, rule_payload")
             .eq("id", memory_id).limit(1).execute()).data or []
    return got[0] if got else None


# ── 规则编译结果(migrations/015, 2026-10-20, D-121) ─────────────────────────
#
# Jev /compile_rules 每条规则的结果按 (memory_id, sha) 一行。sha 是规则原文(+ applicability)的 sha256 前 12 位
# (rulecompile.rule_sha), 规则一改就是新的一行; 旧 sha 的行留着(改回去不用再花钱), 规则删了跟着级联删。

RULE_COMPILE_COLS = "memory_id, sha, result, model, compiled_at"


def rule_compiles_for(sb, memory_ids: list[str], *, stop=None) -> dict[tuple[str, str], dict]:
    """这些规则已经存下的编译结果: ``{(memory_id, sha): 行}``。分块 + 翻页(同 rule_counts_bulk)。

    ⚠️ 出错上抛, 不回空: 回空等于"一条都没编过", 后台会把整个池子重编一遍、白花一轮钱;
    check_rules 那边会把它当成"都还在编", 一条都不查却不报错。
    ``stop``(「本项目的规定」那一页用, 2026-12-09): 每发一次请求前问一句, 到点了抛 TimeoutError(见 _halt)。"""
    out: dict[tuple[str, str], dict] = {}
    ids = [str(i) for i in dict.fromkeys(memory_ids) if i]
    for chunk in db._in_chunks(ids, 100):
        def build(off: int, lim: int, _c=chunk):
            _halt(stop)
            return (sb.table("rule_compiles").select(RULE_COMPILE_COLS)
                      .in_("memory_id", _c)
                      .order("memory_id").order("sha")
                      .range(off, off + lim - 1))
        for r in _paged(build):
            out[(str(r.get("memory_id")), str(r.get("sha")))] = r
    return out


def rule_compiles_upsert(sb, rows: list[dict]) -> int:
    """写编译结果, 撞上 (memory_id, sha) 就覆盖(``--force`` 重编时)。返回写了几行。出错上抛, 由调用方记。"""
    if not rows:
        return 0
    res = sb.table("rule_compiles").upsert(rows, on_conflict="memory_id,sha").execute()
    return len(getattr(res, "data", None) or [])


def existing_memory_ids(sb, memory_ids: list[str]) -> set[str]:
    """这些规则 id 里库里还在的那几个(compile_rules 写编译结果被外键拒掉时用, 2026-10-20 复审)。出错上抛。"""
    out: set[str] = set()
    ids = [str(i) for i in dict.fromkeys(memory_ids) if i]
    for chunk in db._in_chunks(ids, 100):
        res = sb.table("memories").select("id").in_("id", chunk).execute()
        out.update(str(r.get("id")) for r in (getattr(res, "data", None) or []))
    return out


def projects_with_rules(sb) -> list[dict]:
    """``compile-rules --all`` 要过的项目: 有 confirmed 项目规则的项目, 加上 owner 有 confirmed global 规则的项目。

    返回 ``[{"id", "name", "owner_id"}]``, 按名字排。global 规则跟着 owner 的每个项目进池子(同 shared_memories),
    编一次就缓存住, 后面的项目只是命中缓存; ``--force`` 时 CLI 带着同一次运行的 ``seen`` 走, 同一次运行里也只编一次
    (2026-10-20 复审)。运维命令用, 不按调用者过滤(同 backfill)。"""
    pids: set[str] = set()
    owners: set[str] = set()
    for r in _paged(lambda off, lim: (
            sb.table("memories").select("project_id, user_id, scope, memory_type")
              .eq("status", "confirmed")
              .or_("memory_type.is.null,memory_type.eq.rule")
              .order("id")
              .range(off, off + lim - 1))):
        if not db._is_rule_memory(r):
            continue
        if r.get("scope") == "global" and r.get("user_id"):
            owners.add(str(r["user_id"]))
        elif r.get("project_id"):
            pids.add(str(r["project_id"]))
    rows = _paged(lambda off, lim: (
        sb.table("projects").select("id, name, owner_id")
          .order("id").range(off, off + lim - 1)))
    keep = [r for r in rows if str(r.get("id")) in pids or str(r.get("owner_id") or "") in owners]
    return sorted(keep, key=lambda r: (str(r.get("name") or ""), str(r.get("id"))))


def versions_in_project(sb, project_id: str, version_ids: list[str]) -> dict[str, dict]:
    """``version_id`` → ``{"title", "body", "batch_id", "user_id"}``, **只认本项目的**(check_rules 用, 2026-10-20)。

    归属走 ``items_for_versions`` 同一条路: ``items!inner → batches!inner`` 再 ``.eq`` 上 project_id, 别的项目的
    version_id 根本查不出来, 不用在 Python 里再判一次。调用方先把不是 UUID 的挑掉(一个坏值会让 PG 拒掉整条 IN 查询)。
    ``batch_id``(2026-12-02): 这一版所在的批, check_rules 拿它去 batch 记的那一份里读封面文案; 读不到是 None。
    ``user_id``(2026-12-09, W-76): 稿件作者 id, 防止多写手共享项目时错拿他人稿子用自己的个人规则查。"""
    out: dict[str, dict] = {}
    for chunk in db._in_chunks(list(dict.fromkeys(version_ids)), 100):
        res = (sb.table("versions")
                 .select("id, title, body, created_at, "
                         "items!inner(id, user_id, created_at, batch_id, batches!inner(project_id, created_at))")
                 .in_("id", chunk)
                 .eq("items.batches.project_id", project_id)
                 .execute())
        for v in (res.data or []):
            item = v.get("items") or {}
            if not item.get("id"):
                continue
            out[str(v["id"])] = {
                "title": v.get("title") or "",
                "body": v.get("body") or "",
                "batch_id": str(item["batch_id"]) if item.get("batch_id") else None,
                "user_id": str(item["user_id"]) if item.get("user_id") else None,
                "item_created_at": item.get("created_at"),
                "batch_created_at": (item.get("batches") or {}).get("created_at"),
                "version_created_at": v.get("created_at"),
            }
    return out


# ── 后台规则补查要的两次读(core._rule_sweep, 2026-11-11) ───────────────────────────────────────────────
RULE_ANSWERS_CHUNK = 20        # 一次 .in_() 问几版: 一版三四十道规则题, 20 版一页(PAGE)基本装得下, 装不下 _paged 会接着翻


def delivered_versions_between(sb, project_id: str, since: datetime, before: datetime, *,
                               include_author: bool = False) -> list[dict]:
    """这个项目 ``since`` 到 ``before`` 之间建的稿子, 每篇只回交出去的那一版(``items.best_version_id`` 指的; 没指就这段
    时间里最新那一版, 同 ``versions_for_linking`` 的挑法), **旧的在前**: ``[{"id", "created_at"}]``
    (``include_author=True`` 时多带 ``"user_id"``, 供后台规则补查按作者分组选用各自的个人规则池, W-76)。

    补录副本(``batches.params.source == 'ingest'``, 从 TV 笔记复制来的)不回 —— 那不是写作台写的稿子。只取 id、时间和
    归属字段, 不取标题正文。归属同 ``versions_in_project``: ``items!inner → batches!inner`` 再 ``.eq`` 上 project_id。"""
    rows = _paged(lambda off, lim: (
        sb.table("versions")
        .select("id, item_id, version_num, created_at, "
                "items!inner(best_version_id, user_id, batches!inner(project_id, params))")
        .eq("items.batches.project_id", project_id)
        .gte("created_at", since.isoformat()).lte("created_at", before.isoformat())
        .or_("params->>source.is.null,params->>source.neq.ingest", reference_table="items.batches")
        .order("created_at").order("id").range(off, off + lim - 1)))
    by_item: dict[str, list[dict]] = {}
    for v in rows:
        item = v.get("items") or {}
        if is_ingest_batch(item.get("batches")):                 # 老行的 params 还可能是 JSON 字符串
            continue
        t = _ts(v.get("created_at"))
        if v.get("id") and v.get("item_id") and t is not None and since <= t <= before:
            by_item.setdefault(str(v["item_id"]), []).append(v)
    out: list[tuple[datetime, str, dict]] = []
    for vs in by_item.values():
        item0 = vs[0].get("items") or {}
        best = item0.get("best_version_id")
        if best:
            chosen = next((v for v in vs if str(v["id"]) == str(best)), None)   # 交出去的那版不在这段时间里: 这篇不回
        else:
            chosen = max(vs, key=lambda v: (v.get("version_num") or 0, str(v.get("created_at") or "")))
        if chosen is not None:
            entry = {"id": str(chosen["id"]), "created_at": chosen["created_at"]}
            if include_author:
                uid = (chosen.get("items") or {}).get("user_id") or item0.get("user_id")
                entry["user_id"] = str(uid) if uid else None
            out.append((_ts(chosen["created_at"]), str(chosen["id"]), entry))
    return [row for _t, _id, row in sorted(out, key=lambda x: (x[0], x[1]))]


def versions_with_answers(sb, version_ids: list[str], *, run_tag: str) -> set[str]:
    """这几版里, TV 账本(``truth_vault.note_feature_answers``, ``subject_type = 'aw_version'``)在 ``run_tag`` 下已经有答案
    的那些版本 id。check_rules 的规则题按 ``run_tag = 'shadow-rules'`` 落在这里(judge_client.build_rules_request), 有一行
    就是查过了。只取 subject_id 一列; 一次问 RULE_ANSWERS_CHUNK 版, 批里再翻页。**读挂了上抛**(调用方是后台, 自己兜)。"""
    have: set[str] = set()
    ids = list(dict.fromkeys(str(i) for i in (version_ids or ()) if i))
    for chunk in db._in_chunks(ids, RULE_ANSWERS_CHUNK):
        rows = _paged(lambda off, lim, chunk=chunk: (
            sb.schema("truth_vault").table("note_feature_answers")
            .select("subject_id")
            .eq("subject_type", "aw_version").eq("run_tag", run_tag).in_("subject_id", chunk)
            # subject_type / run_tag 钉死了, 剩下这四列就是主键: 排序唯一, 翻页不漏不重
            .order("subject_id").order("question_id").order("question_version").order("extractor")
            .range(off, off + lim - 1)))
        have.update(str(r.get("subject_id")) for r in rows if r.get("subject_id"))
    return have


# ── 「本项目的规定」那一页的「近 30 天查了几篇、守住几篇」(2026-12-09, core.rules_page_data) ──────────────────────────────
# check_rules 每篇稿子问的规则题, 答案由 Jev 落在 TV 账本(judge_client.build_rules_request: subject_type = aw_version,
# subject_id = versions.id, run_tag = shadow-rules, question_id = 编译出来的题号)。每条规则一题一行, 只这一处有逐条的结果:
# 代码查的(score_drafts 的人设 check、check_rules 跑的编译出来的 code)只在 batch_metrics 里留条数, 没有哪条规则。
# 两次读, 都先从**这个项目自己的稿子**出发, 不按规则、也不按题号去问: 账本里没有项目这一列, 按题号问的话 owner 的 global
# 规则会把 owner 别的项目的答案一起拉回来(复审: 读的次数、行数跟着别的项目涨, 过了行数上限连这个项目自己的规则也读不全)。
#   1. 这个项目某个时刻以来建的版本(归属同 versions_in_project: items!inner → batches!inner 再 .eq 上 project_id; 补录副本
#      不算, 同 delivered_versions_between): 只取 id、item_id、时间, 不取标题正文;
#   2. 这些版本在账本里某个时刻以来的规则题答案: 按版本 id 分块(主键就是 subject_type, subject_id 打头), 块里翻页。
# 两样都有行数上限(过了回 None: 读不全就当没读到, 不拿截了一半的数充数), 都收一个 ``stop``: 每发一次请求之前问一句, 到点了
# 抛 TimeoutError —— 页面那边的工作线程过了截止就被放下, 手上最多还有一次读没回来, 读完就停, 不会接着翻页。**读挂了上抛**。
RULE_USAGE_VERSION_CHUNK = 100


def _halt(stop) -> None:
    if stop is not None and stop():
        raise TimeoutError("read stopped: out of time")


def project_versions_since(sb, project_id: str, since: str, *, max_rows: int, stop=None) -> dict[str, dict] | None:
    """这个项目 ``since``(含)以来建的版本: ``{版本 id: {"item_id", "created_at"}}``。补录副本(``batches.params.source ==
    'ingest'``)不算。过了 ``max_rows`` 版回 None。"""
    out: dict[str, dict] = {}

    def build(off: int, lim: int):
        _halt(stop)
        return (sb.table("versions")
                .select("id, item_id, created_at, items!inner(batches!inner(project_id, params))")
                .eq("items.batches.project_id", project_id).gte("created_at", since)
                .or_("params->>source.is.null,params->>source.neq.ingest", reference_table="items.batches")
                .order("created_at").order("id").range(off, off + lim - 1))
    for page in _paged_iter(build):
        for v in page:
            if is_ingest_batch((v.get("items") or {}).get("batches")):     # 老行的 params 还可能是 JSON 字符串
                continue
            if v.get("id") and v.get("item_id"):
                out[str(v["id"])] = {"item_id": str(v["item_id"]), "created_at": v.get("created_at")}
        if len(out) > max_rows:
            return None
    return out


def rule_answers_for_versions(sb, version_ids, since: str, *, run_tag: str, subject_type: str, max_rows: int,
                              stop=None) -> list[dict] | None:
    """这几版 ``since``(含)以来在 TV 账本里的答案行(``run_tag`` 下, 每道题都在): ``subject_id, question_id, answer, prob,
    invalid_reason, extracted_at``。不取 evidence(稿子原文片段)。过了 ``max_rows`` 行回 None。"""
    out: list[dict] = []
    ids = list(dict.fromkeys(str(v) for v in (version_ids or ()) if v))
    for chunk in db._in_chunks(ids, RULE_USAGE_VERSION_CHUNK):
        def build(off: int, lim: int, _c=chunk):
            _halt(stop)
            return (sb.schema("truth_vault").table("note_feature_answers")
                    .select("subject_id, question_id, answer, prob, invalid_reason, extracted_at")
                    .eq("subject_type", subject_type).eq("run_tag", run_tag)
                    .in_("subject_id", _c).gte("extracted_at", since)
                    # subject_type / run_tag 钉死了, 剩下这四列就是主键: 排序唯一, 翻页不漏不重
                    .order("subject_id").order("question_id").order("question_version").order("extractor")
                    .range(off, off + lim - 1))
        for page in _paged_iter(build):
            out += page
            if len(out) > max_rows:
                return None
    return out


def update_memory_fields(sb, memory_id: str, fields: dict) -> dict | None:
    """就地改一条规则的状态字段。返回改完之后**库里的**那一行。

    ⚠️ 白名单是硬的: 这个函数只允许改状态, 不允许改 ``content`` /
    ``user_id`` / ``scope`` / ``project_id``。改内容是另一回事(要重新算向量、
    要重新计票), 混在一个入口里迟早有人顺手把归属字段也改了 —— 那是越权写。
    """
    allowed = {"status", "muted_until", "severity", "applicability", "frequency"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"update_memory_fields 不接受这些字段: {sorted(bad)}")
    if not fields:
        raise ValueError("update_memory_fields 至少要改一个字段")
    res = (sb.table("memories").update(dict(fields))
             .eq("id", memory_id).execute())
    rows = getattr(res, "data", None) or []
    # ⚠️ 拿不到回显行就再读一次, **不要**把入参当成结果返回。
    # 「回报入参而不是库里的值」正是 record_rule 那条 severity bug 当初藏了
    # 这么久的原因: 库里没改, 返回值却说改了。(core.record_rule 的注释)
    return rows[0] if rows else memory_row(sb, memory_id)


# ── 规定页上停用 / 恢复(2026-12-10, docs/deskcore.md §3.50): 只走 027 的 deskcore_rule_set_state ──────────────────────
# 页面上的改动**只**经过这个函数: 它在一个事务里锁住那条规则、核归属和分层权限、比对「我看到的是这样」(_expect)、改两个状态
# 字段、往 rule_edits 记一行。改档位时应用自己不 UPDATE memories、不往 rule_edits 插行(改档位的留痕只有这个函数和下面的
# deskcore_rule_undo 写)。没有「函数不在就退回直写」那条路: 函数不在页面上就是改不了(core 把它报成 off), 不悄悄换成不留痕的写法。
# 2026-12-11 起对话里的 set_rule_state 也走它(via='chat', §3.52)。只有对话那一路在函数不在时退回 update_memory_fields 直写
# (并记一行警告), 因为对话里改档位在 027 之前就能用; 页面那一路照旧没有这条退路。
# 唯一的例外是 record_rule 新记 / 合并(§3.53): 按 025 开头的约定, 应用在 upsert_memory 之后直接插一行(rule_edits_append,
# action 'create' / 'merge'), 不经函数。
RULE_EDITS_TABLE = "rule_edits"
RULE_SET_STATE_FN = "deskcore_rule_set_state"
# 027 里 deskcore_rule_set_state 的 10 个参数名(tests/test_rules_page_edit.py 对着 027 的 SQL 核)
RULE_SET_STATE_ARGS = ("_memory_id", "_project_id", "_user_id", "_fields", "_via", "_by_name",
                       "_expect", "_by_key", "_team_id", "_team_rule_admin")
# rule_set_state 能往外交 after 里的哪几样: 只有 027 允许改的四个档位字段, 规则原文和别的列一律不交
RULE_STATE_FIELDS = ("status", "muted_until", "severity", "applicability")
RULE_SET_STATE_KEEP = ("status", "muted_until")         # 页面那一路只要这两样(默认)


def rule_edits_count_by_key(sb, by_key: str, since_iso: str, cap: int, *, skip_own: bool = False) -> int:
    """这把钥匙(``by_key`` 指纹)从 ``since_iso`` 起在页面上(``via = 'page'``)记了几行, 数到 ``cap`` 为止(规定页每把钥匙
    每小时的限额用)。对话里的改动(``via = 'chat'``, 2026-12-11 起也带 by_key)不算进页面的限额。
    只取编号: before / after 里是规则原文, 不读。``skip_own``: 「我的写法」里的改动(自己的规则和文风, deskcore/mywriting.py)
    不数, 它们另有一个限额 —— 一条规则用在四个项目, 改一次就是四行。"""
    query = (sb.table(RULE_EDITS_TABLE).select("id")
               .eq("by_key", by_key).eq("via", "page").gte("created_at", since_iso))
    if skip_own:
        query = query.is_("before->>_op", "null").is_("after->>_op", "null").is_("after->>style_op", "null")
    return len(getattr(query.limit(int(cap)).execute(), "data", None) or [])


# record_rule 新记 / 合并的那一行(2026-12-11, docs/deskcore.md §3.53): 只许这几个键, id / created_at 用默认值, undoes 不带
_RULE_EDITS_APPEND_KEYS = frozenset(("project_id", "memory_id", "target", "action", "before", "after", "via", "by_name",
                                     "by_key"))
_RULE_EDITS_BY_KEY_RE = re.compile(r"[0-9a-f]{8,16}")


def rule_edits_append(sb, row: dict) -> None:
    """record_rule 新记 / 合并时往 ``rule_edits`` 直接插一行(025 开头的约定: 不另建函数, 应用以 service_role 直接 INSERT)。

    发之前按 025 的 CHECK 核一遍形状, 不对抛 ValueError(一个字节都不发): ``target`` 是 'rule' 且 ``memory_id`` 不空;
    ``action`` 只能是 'create' / 'merge'; ``before`` 是 NULL; ``after`` 是不带 ``embedding`` 的对象; ``via`` 是 'chat';
    ``by_name`` 1~40 字、首尾没有空白、没有控制字符; ``by_key`` 是 NULL 或 8~16 位小写十六进制; 只许那九个键(不带 id /
    created_at / undoes)。插完不要回显(``returning="minimal"``): after 里是规则原文, 不往回带, 这里也从不记日志。
    库里的报错原样上抛(调用方只记错误类型和码: CHECK 失败的报错里带整行)。"""
    if not isinstance(row, dict) or not set(row) <= _RULE_EDITS_APPEND_KEYS:
        raise ValueError("rule_edits_append takes only its nine columns")
    mid = row.get("memory_id")
    if row.get("target") != "rule" or not isinstance(mid, str) or not mid.strip():
        raise ValueError("rule_edits_append needs target 'rule' and a memory_id")
    if row.get("action") not in ("create", "merge"):
        raise ValueError("rule_edits_append only logs create / merge")
    pid = row.get("project_id")
    if pid is not None and (not isinstance(pid, str) or not pid.strip()):
        raise ValueError("rule_edits_append needs project_id to be a string or None")
    after = row.get("after")
    if row.get("before") is not None or not isinstance(after, dict) or "embedding" in after:
        raise ValueError("rule_edits_append needs before NULL and an after object without embedding")
    if row.get("via") != "chat":
        raise ValueError("rule_edits_append only logs via 'chat'")
    name = row.get("by_name")
    if (not isinstance(name, str) or not 1 <= len(name) <= 40 or name != name.strip()
            or any(unicodedata.category(ch) == "Cc" for ch in name)):
        raise ValueError("rule_edits_append needs a 1-40 character by_name")
    key = row.get("by_key")
    if key is not None and not (isinstance(key, str) and _RULE_EDITS_BY_KEY_RE.fullmatch(key)):
        raise ValueError("rule_edits_append needs by_key to be NULL or 8-16 lowercase hex characters")
    sb.table(RULE_EDITS_TABLE).insert(dict(row), returning="minimal").execute()


def rule_set_state(sb, args: dict, *, keep: tuple[str, ...] = RULE_SET_STATE_KEEP) -> dict:
    """调一次 027 的 ``deskcore_rule_set_state``(参数名必须正好是那 10 个)。

    函数回 ``TABLE(edit_id BIGINT, before JSONB, after JSONB)``, 一行: 真改了 ``edit_id`` 是新记的那一行的编号, 没改(本来就是
    这样)是 NULL。这里只往外交 ``edit_id`` 和 ``after`` 里 ``keep`` 那几个档位字段(默认 ``status`` / ``muted_until``, 页面那一路
    用; 对话那一路另要 ``applicability``)—— before / after 里有规则原文, 不往外带; ``keep`` 只能是 ``RULE_STATE_FIELDS`` 里的。
    形状不对抛 RuntimeError; 库里的报错原样上抛(由调用方按错误码和 HINT 分, 不看报错原文)。"""
    if set(args) != set(RULE_SET_STATE_ARGS):
        raise ValueError("deskcore_rule_set_state takes exactly its 10 named arguments")
    keep = tuple(keep)
    if not keep or not set(keep) <= set(RULE_STATE_FIELDS):
        raise ValueError("rule_set_state only hands back the rule state fields")
    data = getattr(sb.rpc(RULE_SET_STATE_FN, dict(args)).execute(), "data", None)
    row = data[0] if isinstance(data, list) and data else None
    if not isinstance(row, dict):
        raise RuntimeError("deskcore_rule_set_state returned an unexpected shape")
    edit_id = row.get("edit_id")
    if edit_id is not None and (isinstance(edit_id, bool) or not isinstance(edit_id, int)):
        raise RuntimeError("deskcore_rule_set_state returned an unexpected edit_id")
    after = row.get("after")
    if after is not None and not isinstance(after, dict):
        raise RuntimeError("deskcore_rule_set_state returned an unexpected after")
    return {"edit_id": edit_id,
            "after": {k: (after or {}).get(k) for k in keep} if after is not None else None}


def rule_set_state_missing(exc: Exception) -> bool:
    """027 的 ``deskcore_rule_set_state`` 是不是还没建(对话里 set_rule_state 的那条直写退路用, D-235)。判据同
    ``style_cas_missing``, 故意比 ``rpc_missing`` 窄: 那边连 "does not exist" 都认, 缺表(42P01)、缺列(42703)这类真故障
    也会被当成「没跑 027」, 静默退回不留痕的直写(规定页的撤销也就找不到这次改动)。

    · 带 code 的: 只看 code —— PGRST202, 或 42883 且报错点了这个函数的名字(函数体里调的别的函数不存在也是 42883)。
    · 不带 code 的: 只认 pgrst202, 或点了函数名的 "could not find the function" / 带引号的 "42883"。
    """
    msg = str(exc).lower()
    named = RULE_SET_STATE_FN in msg
    code = str(getattr(exc, "code", "") or "").upper()
    if code:
        return code == "PGRST202" or (code == "42883" and named)
    if "pgrst202" in msg:
        return True
    return named and ("could not find the function" in msg or '"42883"' in msg or "'42883'" in msg)


# ── 规定页上「最近改过的」和撤销(2026-12-11, docs/deskcore.md §3.51) ─────────────────────────────────────────────
# 撤销同样只走 027 的 deskcore_rule_undo: 按编号锁那条规则、核归属和分层权限、核「之后没再改过、留痕之外没改过、没撤过、
# 没挪过」、改回去、记一行(undoes 指着被撤的那一次)。应用自己不 UPDATE memories、不往 rule_edits 插行。
RULE_UNDO_FN = "deskcore_rule_undo"
# 027 里 deskcore_rule_undo 的 8 个参数名(tests/test_rules_page_edit.py 对着 027 的 SQL 核)
RULE_UNDO_ARGS = ("_edit_id", "_project_id", "_user_id", "_via", "_by_name", "_by_key", "_team_id", "_team_rule_admin")
RULE_EDITS_RECENT_LIMIT = 60
# 「最近改过的」那一读取哪几样: 八个普通列 + before / after 里四个字段各取一次(PostgREST 的 JSON 路径, 别名在冒号前)。
# **从不取整列 before / after**: 那是整行快照, 里面有规则原文(别的写手的个人规则也在里面, 读回来之后才筛就晚了)。
# 也不取 by_key(钥匙指纹, 页面上用不着)。
_RULE_EDITS_RECENT_PLAIN = ("id", "memory_id", "created_at", "via", "by_name", "undoes", "target", "action")
_RULE_EDITS_RECENT_PATHS = (("b_status", "before", "status"), ("a_status", "after", "status"),
                            ("b_muted", "before", "muted_until"), ("a_muted", "after", "muted_until"),
                            ("b_sev", "before", "severity"), ("a_sev", "after", "severity"),
                            ("b_app", "before", "applicability"), ("a_app", "after", "applicability"),
                            ("b_layer", "before", "layer"), ("a_layer", "after", "layer"))
RULE_EDITS_RECENT_COLS = ", ".join(_RULE_EDITS_RECENT_PLAIN
                                   + tuple(f"{alias}:{col}->>{key}" for alias, col, key in _RULE_EDITS_RECENT_PATHS))
_RULE_EDITS_RECENT_KEYS = _RULE_EDITS_RECENT_PLAIN + tuple(alias for alias, _c, _k in _RULE_EDITS_RECENT_PATHS)


def _is_bigint(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def rule_edits_recent(sb, project_id: str, limit: int = RULE_EDITS_RECENT_LIMIT) -> list[dict]:
    """这个项目最近 ``limit`` 次规则改动(新的在前), 一次读: 只有 ``RULE_EDITS_RECENT_COLS`` 那几样, 没有规则原文。

    全局规则的改动 ``project_id`` 是 NULL, 读不到(页面上本来也不列)。哪几行该给这个人看由调用方按页面上的规则筛
    (别的写手的个人规则的改动不给看)。形状轻轻核一下: 回的不是列表抛 RuntimeError; 不是字典、``id`` 不是整数、
    ``undoes`` 既不是 NULL 也不是整数的那几行丢掉; 每行只留上面那几个键。库里的报错原样上抛。"""
    res = (sb.table(RULE_EDITS_TABLE).select(RULE_EDITS_RECENT_COLS)
             .eq("project_id", str(project_id)).order("id", desc=True)
             .limit(int(limit)).execute())
    data = getattr(res, "data", None)
    if not isinstance(data, list):
        raise RuntimeError("rule_edits returned an unexpected shape")
    out = []
    for row in data:
        if not isinstance(row, dict) or not _is_bigint(row.get("id")):
            continue
        if row.get("undoes") is not None and not _is_bigint(row.get("undoes")):
            continue
        out.append({k: row.get(k) for k in _RULE_EDITS_RECENT_KEYS})
    return out


def rule_edit_memory_id(sb, edit_id: int, project_id: str) -> str | None:
    """这一次改动改的是哪条规则(只认这个项目的)。"""
    rows = (sb.table(RULE_EDITS_TABLE).select("memory_id").eq("id", int(edit_id)).eq("project_id", str(project_id)).limit(1)
            .execute()).data or []
    return str(rows[0]["memory_id"]) if rows and rows[0].get("memory_id") else None


def rule_undo(sb, args: dict) -> dict:
    """调一次 027 的 ``deskcore_rule_undo``(参数名必须正好是那 8 个)。

    函数回 ``TABLE(edit_id BIGINT, before JSONB, after JSONB)``, 一行: ``edit_id`` 是新记的那一行(撤销那一行)的编号。
    before / after 是整行(含规则原文), 这里只往外交两边的 ``status`` / ``muted_until``。形状核法同 ``rule_set_state``:
    不对抛 RuntimeError; 库里的报错原样上抛(调用方按错误码和 HINT 分, 不看报错原文)。"""
    if set(args) != set(RULE_UNDO_ARGS):
        raise ValueError("deskcore_rule_undo takes exactly its 8 named arguments")
    data = getattr(sb.rpc(RULE_UNDO_FN, dict(args)).execute(), "data", None)
    row = data[0] if isinstance(data, list) and data else None
    if not isinstance(row, dict):
        raise RuntimeError("deskcore_rule_undo returned an unexpected shape")
    edit_id = row.get("edit_id")
    if edit_id is not None and not _is_bigint(edit_id):
        raise RuntimeError("deskcore_rule_undo returned an unexpected edit_id")
    out: dict = {"edit_id": edit_id}
    for side in ("before", "after"):
        snap = row.get(side)
        if snap is not None and not isinstance(snap, dict):
            raise RuntimeError(f"deskcore_rule_undo returned an unexpected {side}")
        out[side] = {k: snap.get(k) for k in ("status", "muted_until")} if snap is not None else None
    return out


# ── 正负例(个人层, 带向量) ────────────────────────────────────────────────

def labeled_examples(sb, project_id: str, label: str,
                     user_id: str | None = None, limit: int = 60, *,
                     vectors: bool = True) -> list[dict]:
    """取正/负例候选。简报只展示反例的标题和正文节选，传 vectors=False 不取向量。

    走 PostgREST embedded inner join(``batches!inner(project_id)``) —— 与
    db.list_example_items 同一个做法, 绕开「最近 50 batch 窗口」那个坑
    (TV 同步进来的 special batch 一滚出窗口就读不到, 飞轮中断)。

    user_id 非空时只取本人的: 正负例是个人风格资产, 属私有层。

    补录副本(``batches.params.source == 'ingest'``, tv-sync / ingest_published 从已发的帖抄进来的)**永远不回**(回流闸 v1 的
    A5, 2026-11-12): 那是没过任何一道检查的帖的原文, 被标成正例就会整篇进简报。今天库里一条这样的标注都没有(11-12 核过),
    这里把这条路堵上。在 Python 里认(同 versions_for_linking: params 在老行 / 假件里可能是字符串), 所以是先取 ``limit``
    条再筛 —— 真有人标了副本, 这一次回的会少几条, 不会多出一条副本。
    """
    embedding = ", embedding" if vectors else ""
    q = (sb.table("items")
           .select("id, best_version_id, created_at, user_id, "
                   f"versions(id, title, body, version_num{embedding}), "
                   "batches!inner(project_id, params)")
           .eq("batches.project_id", project_id)
           .eq("example_label", label)
           .order("created_at", desc=True)
           .limit(limit))
    if user_id:
        q = q.eq("user_id", user_id)
    try:
        res = q.execute()
    except Exception:
        logger.exception("read %s examples failed (project=%s)", label, project_id)
        return []

    out: list[dict] = []
    for item in (res.data or []):
        if is_ingest_batch(item.get("batches")):        # A5: 补录副本不当正负例(见 docstring)
            continue
        versions = item.get("versions") or []
        if not versions:
            continue
        best = item.get("best_version_id")
        chosen = next((v for v in versions if v.get("id") == best), None)
        if chosen is None:
            chosen = max(versions, key=lambda v: v.get("version_num") or 0)
        title = (chosen.get("title") or "").strip()
        body = (chosen.get("body") or "").strip()
        if not (title or body):
            continue
        out.append({
            "item_id": item["id"],
            "version_id": chosen.get("id"),
            "title": title,
            "body": body,
            # select("*") 之外的显式取列同样会把 pgvector 带回字符串形态,
            # 这里统一归一(同 db.list_memories 的 R-034 处理)。
            "embedding": db._parse_pgvector(chosen.get("embedding")) if vectors else None,
        })
    return out


def item_owner(sb, item_id: str) -> str | None:
    """item 归谁。label_example 校验归属用 —— service_role 绕了 RLS, 归属校验
    必须自己做, 否则任何人都能改别人的正负例池。"""
    res = sb.table("items").select("user_id").eq("id", item_id).limit(1).execute()
    rows = res.data or []
    return rows[0].get("user_id") if rows else None


# ── 发牌台账 ──────────────────────────────────────────────────────────────

# 简报里最多回带几个"抽了没写"的坐标。够模型接着写, 又不至于把简报撑爆
# (codex review on #86: 只报个数的话, 新开一场对话根本不知道是哪几个)。
ANGLE_DEBT_SAMPLE = 12

# 排除的 key 太多时 URL 会很长(not.in 拼在查询串里): 一个人一周查重带过的牌远到不了这个数, 到了就只排除其中这么多个
ANGLE_DEBT_EXCLUDE_MAX = 200


def public_dims(dims):
    """台账 dims 里给模型 / 给人看的那一份: 去掉下划线开头的键(angle cards v2 的 ``_draw`` 记账块就在 dims 里)。

    台账的 dims 是 RPC 原样存下的 jsonb: 四个主维度之外, v2 发的牌多一个 ``_draw``(来源、概率、批次 —— 只给
    service_role 的 v_angle_outcomes 和 draw-report 用)。凡是 dims 要回给模型的地方都过这一道, 不然模型会把记账块
    当成坐标的一部分念出来、照着写。不是 dict 的原样返回(老行 / 假件里可能是 None)。"""
    if not isinstance(dims, dict):
        return dims
    return {k: v for k, v in dims.items() if not str(k).startswith("_")}


def angle_debt(sb, project_id: str, user_id: str | None, days: int,
               *, sample: int = ANGLE_DEBT_SAMPLE, oldest_first: bool = False,
               exclude_keys=None, since: str | None = None, until: str | None = None) -> dict:
    """这个人在这个项目里, 近 ``days`` 天抽了没写的角度: 个数 + 具体是哪几个。

    给 build_writing_brief 在每场对话开头回显用(D-071)。发牌台账上"抽了没销账"
    的坐标只占坑 1 天(recent_angle_keys 的第二档), 所以它们不会长期锁死组合空间;
    真正的代价是**没人知道上一场停在了哪**: 2026-09-20 查生产库, 7 天里发出去 214
    个角度只有 20 个销了账, 其中 138 个所在的会话连一篇稿都没入库。开一场新对话时
    把这个数摆在简报里, 比事后在 /health 上看一个百分比有用。

    只数**调用者自己**抽的: 队友抽的牌不该记在你头上(同 scope='global' 的私有口径)。
    user_id 缺失时返回 0 —— 宁可不报, 不报错。

    ⚠️ 两件事都是 codex review on #86 指出来的, 别退回去:
      · **个数走服务端精确计数**(count='exact', head=True), 不是数取回来的行数。
        一个人一周抽爆 1000 个坐标不常见但可能, 而 PostgREST 默认 max-rows 就是
        1000 —— 取回来再 len() 会在那一刻悄悄报成 1000, 正好是最该喊的时候失真。
      · **要回带具体坐标**。新开一场对话时上一次 draw_angles 的返回早就不在上下文里,
        只报个数等于让模型"去写完你不知道是哪几个的角度" —— 它只能忽略, 或者再抽一批,
        恰好是这条提醒要防的事。所以带最近 ``sample`` 个 angle_key + dims 回去。

    ``oldest_first=True`` (W-29, 2026-10-23, 给 core.archive_pending 用): 同一条查询按 drawn_at 从早到晚取,
    多回一个 ``oldest_drawn_at`` = 还挂着的牌里最早那张是哪会儿抽的; 这时 ``last_drawn_at`` 不填(取回来的是最早的
    几行, 最近一次是哪会儿这一次不知道), ``angles`` 是最早的那几个。默认(从晚到早)的返回形状一个键都不变 ——
    简报原样回显它。

    ``exclude_keys`` (W-38, 2026-10-29): 这些 angle_key 不算(查重时带过的牌 —— 稿子写出来了, 发出去以后 tv-sync 从飞书
    对回来销账; 再报"抽了没写"会让模型按同一张牌再写一篇)。最多排除 ANGLE_DEBT_EXCLUDE_MAX 个。给 ``{angle_key: 最近一次
    查重的时刻}`` 时只排除那次查重之前抽的: 没销的牌一天后回池子, 同一张牌之后又抽到一次, 那一次还没写(codex on aw#132)。

    ``since`` (2026-10-30, 见 core.ANGLE_DEBT_SINCE): 比它早抽的不算, 和 ``days`` 取晚的那个当起点。``since_days``
    照旧回 ``days``(返回形状一个键都不变)。读不懂的 ``since`` 当没给, 按 ``days`` 数。

    ``until`` (2026-10-30 复审, 见 core.ANGLE_DEBT_MIN_AGE): 比它晚抽的也不算 —— 刚抽的牌多半有人正在写(一个团队共用一个
    身份, 分不出是谁抽的)。两次查询(主查询和"查重之后又抽到"那次)都按它截, 个数和列出来的坐标同一个口径。
    """
    out = {"unconsumed": 0, "since_days": days, "last_drawn_at": None, "angles": []}
    if oldest_first:
        out["oldest_drawn_at"] = None
    if not user_id:
        return out

    start = iso_ago(days)
    floor = _ts(since) if since else None
    if floor is not None and floor > _ts(start):
        start = floor.isoformat()
    # 一次请求拿两样: count='exact' 是**分页之前**算的(PostgREST 如此, 假件也钉着
    # 这一点), 所以 range 只影响回几行、不影响这个数。同 store.fingerprint_stats。
    checked_at = exclude_keys if isinstance(exclude_keys, dict) else {k: None for k in (exclude_keys or ())}
    skip = sorted(k for k in checked_at if k)[:ANGLE_DEBT_EXCLUDE_MAX]
    try:
        q = (sb.table("angle_ledger").select("angle_key, dims, drawn_at", count="exact")
               .eq("project_id", project_id).eq("drawn_by", user_id)
               .is_("consumed_version_id", "null")
               .gte("drawn_at", start))
        if until:
            q = q.lte("drawn_at", until)
        if skip:
            q = q.not_.in_("angle_key", skip)
        res = (q.order("drawn_at", desc=not oldest_first)
                .range(0, max(sample, 1) - 1).execute())
    except Exception:
        logger.exception("read angle debt failed (project=%s)", project_id)
        return out
    rows = res.data or []
    total = res.count if res.count is not None else len(rows)
    timed = [k for k in skip if _ts(checked_at.get(k)) is not None]
    if timed:
        # 排除掉的 key 里, 查重之后才又抽到的那几次照旧算欠着。读失败就不加回来(少报几张, 不弄坏简报)
        try:
            aq = (sb.table("angle_ledger").select("angle_key, dims, drawn_at")
                  .eq("project_id", project_id).eq("drawn_by", user_id)
                  .is_("consumed_version_id", "null").gte("drawn_at", start))
            if until:
                aq = aq.lte("drawn_at", until)
            again = aq.in_("angle_key", timed).range(0, 999).execute().data or []
        except Exception:                               # noqa: BLE001
            logger.warning("read redrawn angle debt failed (project=%s)", project_id, exc_info=True)
            again = []
        again = [r for r in again if (t := _ts(r.get("drawn_at"))) is not None
                 and t > _ts(checked_at.get(str(r.get("angle_key"))))]
        if again:
            total += len(again)
            rows = sorted(rows + again, key=lambda r: _ts(r.get("drawn_at")) or datetime.min.replace(tzinfo=timezone.utc),
                          reverse=not oldest_first)[:max(sample, 1)]
    out["unconsumed"] = int(total)
    if rows:
        out["oldest_drawn_at" if oldest_first else "last_drawn_at"] = rows[0].get("drawn_at")
        # dims 原样回给简报 / score_drafts / archive_pending: v2 的 ``_draw`` 记账块不能跟着出去(public_dims)
        out["angles"] = [{"angle_key": r.get("angle_key"), "dims": public_dims(r.get("dims"))}
                         for r in rows]
    return out


def angle_leak(sb, days: int) -> list[dict]:
    """近 ``days`` 天每个项目发了多少角度、多少个销了账(= 稿子真入库了)。

    给 core.pipeline_leak 用。翻页读, 不 .limit —— PostgREST 的 max-rows 默认
    1000 超过就静默截断, 而一周的台账在忙的时候能过千。
    """
    since = iso_ago(days)
    per: dict[str, dict] = {}
    start = 0
    while True:
        page = (sb.table("angle_ledger")
                  .select("project_id, consumed_version_id")
                  .gte("drawn_at", since)
                  .order("drawn_at", desc=True).order("id", desc=True)
                  .range(start, start + PAGE - 1).execute()).data or []
        for r in page:
            d = per.setdefault(r["project_id"], {"project_id": r["project_id"],
                                                 "name": "", "drawn": 0, "consumed": 0})
            d["drawn"] += 1
            if r.get("consumed_version_id"):
                d["consumed"] += 1
        if len(page) < PAGE:
            break
        start += PAGE
    if per:
        names = (sb.table("projects").select("id, name")
                   .in_("id", list(per)).execute()).data or []
        for n in names:
            if n.get("id") in per:
                per[n["id"]]["name"] = n.get("name") or ""
    return sorted(per.values(), key=lambda d: d["drawn"] - d["consumed"], reverse=True)


def recent_angle_keys(sb, project_id: str, avoid_days: int) -> set[str]:
    """近期用过的角度组合。

    两档时效:
      · 真出了稿的(consumed_version_id 非 NULL)按 **consumed_at** 算 avoid_days
      · 只抽了没写的(占位)按 drawn_at 算 1 天 —— 抽了不写不该长期占坑, 否则
        连点几次发牌就把组合空间锁死了

    ⚠️ consumed 那一档【必须按 consumed_at 而不是 drawn_at】: 审稿定稿常常拖
    几天, 若按 drawn_at 算, 一条今天刚定稿、但上个月抽的角度会立刻不在避重集里
    (drawn_at 已超窗), 下一批马上重用刚发出去的角度。avoid_days 调小时更明显。
    """
    keys: set[str] = set()
    try:
        used = (sb.table("angle_ledger").select("angle_key")
                  .eq("project_id", project_id)
                  .not_.is_("consumed_version_id", "null")
                  .gte("consumed_at", iso_ago(avoid_days)).execute()).data or []
        keys.update(r["angle_key"] for r in used)
        held = (sb.table("angle_ledger").select("angle_key")
                  .eq("project_id", project_id)
                  .is_("consumed_version_id", "null")
                  .gte("drawn_at", iso_ago(1)).execute()).data or []
        keys.update(r["angle_key"] for r in held)
    except Exception:
        logger.exception("read angle ledger failed (project=%s); "
                         "drawing WITHOUT cross-batch avoidance", project_id)
    return keys


def reserve_angles(sb, project_id: str, candidates: list[dict],
                   want: int, user_id: str | None,
                   avoid_days: int) -> list[dict] | None:
    """原子预留: 走 deskcore_reserve_angles RPC。

    读避重集 + 挑 + 插入三步在一个事务里, 同项目由事务级 advisory lock 串行化。
    不这样做的话, 两个队友同时发牌会各自读到"没用过"再各自插入, 同一个角度被
    两批同时用掉, 而两边都报告成功。

    candidates 过量供给(远多于 want), 函数取前 want 个可用的。
    返回 [{"angle_key","dims"}, ...]; RPC 不存在(迁移没跑)时返回 None,
    由调用方决定怎么降级。
    """
    if want <= 0 or not candidates:
        return []
    try:
        res = sb.rpc("deskcore_reserve_angles", {
            "_project_id": project_id,
            "_candidates": candidates,
            "_drawn_by": user_id,
            "_want": want,
            "_avoid_days": avoid_days,
        }).execute()
    except Exception as exc:
        # 判据走 rpc_missing —— 这里原来是它的**第二份手抄**(同样三个条件)。
        # 两份迟早漂开, 而漂开的后果是"某一路把真故障当成没跑迁移、静默降级",
        # 正是 rpc_missing 的 docstring 一直在防的事。(codex review · #63)
        if rpc_missing(exc):
            logger.error("deskcore_reserve_angles RPC 不存在 —— migrations/001 还没跑? "
                         "本次降级为非原子发牌(并发时可能撞车)。")
            return None
        raise
    return [{"angle_key": r.get("reserved_key"), "dims": r.get("reserved_dims") or {}}
            for r in (res.data or []) if r.get("reserved_key")]


def record_draw(sb, project_id: str, angles: list[dict], user_id: str | None) -> None:
    """非原子降级路径: RPC 不可用时直接插台账。

    失败不阻塞发牌, 但必须留痕 —— 否则下次避重静默失效。
    """
    if not angles:
        return
    # drawn_at 库里有 DEFAULT NOW(), 但这里显式写: 降级路径自己该是完整的
    # (consume_angle 写 consumed_at 也是显式的), 而且 pipeline_leak 按它筛窗口。
    now = iso_now()
    rows = [{"project_id": project_id, "angle_key": a["angle_key"],
             "dims": a["dims"], "drawn_by": user_id, "drawn_at": now}
            for a in angles]
    try:
        sb.table("angle_ledger").insert(rows).execute()
    except Exception:
        logger.exception("write angle_ledger failed (project=%s); cross-batch "
                         "avoidance will not see this draw", project_id)


def relabel_draw_layer(sb, project_id: str, angle_key: str, batch_id: str, dims: dict) -> bool:
    """这一批刚预留到的那一行(project_id + angle_key + dims._draw.b = 这一批 + 还没销账)换成 ``dims``(只是 _draw.ly 改了 /
    去掉了): RPC 跳过被并发抢走的主牌、顶上来的牌带错了贴型时, draw_angles 把贴型对回写手要的篇数, 台账跟着改(Codex review
    on aw#141)。回是否真改到了行。

    失败(查询出错、一行都没对上)只记 warning、回 False, 不拦发牌 —— 卡面照样用对过的贴型, 只是台账上那一行还是原来的。"""
    try:
        res = (sb.table("angle_ledger").update({"dims": dims})
                 .eq("project_id", project_id).eq("angle_key", angle_key)
                 .eq("dims->_draw->>b", str(batch_id))
                 .is_("consumed_version_id", "null").execute())
    except Exception as exc:                            # noqa: BLE001 — 发牌照发
        logger.warning("relabel draw layer failed (project=%s, key=%s, batch=%s): %s", project_id, angle_key,
                       batch_id, f"{type(exc).__name__}: {exc}"[:200])
        return False
    if not (res.data or []):
        logger.warning("relabel draw layer matched no ledger row (project=%s, key=%s, batch=%s)", project_id,
                       angle_key, batch_id)
        return False
    return True


def consume_angle(sb, project_id: str, angle_key: str, version_id: str,
                  *, user_id: str | None = None, row: dict | None = None) -> bool:
    """把台账里这个角度标成已消耗。返回【是否真的改到了行】。

    ``row``(给了的话, review on aw#141): 销成了就往里放销的那一行 ``{"id": 行 id, "layer": 卡上标的贴型代号}``(没标贴型
    ``layer`` 是 None)。commit_drafts 拿它定这一篇的贴型, 不用销完再按版本读一次台账 —— 那一次读失败的话只能退回按 key
    找(最近抽的那一行), 同一个 key 台账里有两行没销的时候和 check_rules(按销的那一行找)方向相反。没销成不动它。

    ⚠️ 必须看受影响行数, 不能只看"没抛异常"。没有匹配的未消耗行时(最典型:
    非原子降级路径里 record_draw 的插入失败了, 台账根本没这一行), PostgREST
    照样返回成功、data 为空 —— 直接 return True 会让 commit_drafts 报告
    "已消耗", 而这个角度在台账上并不存在, 下一批立刻能再抽到同一个坐标。
    避重静默失效, 且没有任何痕迹。(codex review round-5 P2)

    ⚠️ **只销一行, 而且优先销调用者自己那一行**(codex review on #86)。
    同一个坐标在占坑过期(1 天)之后会被重新发出去, 于是台账里可能同时躺着
    两条未消耗的行 —— 甲上周抽了没写, 乙今天抽了并写完。按 (project, key)
    一把 update 会把甲那条也标成"消耗", 而这一篇并不是甲写的: 甲的欠账凭空
    消失(angle_debt 少算), consumed_version_id 还指向乙的稿子, 追溯也错。
    找不到自己那条时才退回最早的未消耗行 —— 那是队友把坐标转交给你的情形。
    """
    try:
        rows = (sb.table("angle_ledger").select("id, drawn_by, dims")
                  .eq("project_id", project_id).eq("angle_key", angle_key)
                  .is_("consumed_version_id", "null")
                  .order("drawn_at", desc=False)
                  .range(0, 49).execute()).data or []
    except Exception:
        logger.exception("mark angle consumed failed (lookup): %s", angle_key)
        return False
    if not rows:
        logger.warning(
            "angle %s (project=%s) had no unconsumed ledger row to mark; "
            "cross-batch avoidance will not see it as used", angle_key, project_id)
        return False
    mine = [r for r in rows if user_id and r.get("drawn_by") == user_id]
    target = (mine or rows)[0]
    if not mine and user_id:
        logger.info("angle %s (project=%s) 销的是别人抽的那一行(%s) —— 坐标转交, "
                    "不是本人发的牌", angle_key, project_id, target.get("drawn_by"))
    try:
        res = (sb.table("angle_ledger")
                 .update({"consumed_version_id": version_id, "consumed_at": iso_now()})
                 .eq("id", target["id"])
                 .is_("consumed_version_id", "null").execute())
    except Exception:
        logger.exception("mark angle consumed failed: %s", angle_key)
        return False
    if not (res.data or []):
        # 选中那一行在这两步之间被别人销掉了(并发)。不是"台账没这行", 但结果一样:
        # 这一篇没能挂上坐标, 照实报 False, 由调用方汇总进 angle_ledger_warning。
        logger.warning("angle %s (project=%s) 选中的台账行已被并发销账, 本次没销成",
                       angle_key, project_id)
        return False
    if row is not None:
        row.update(id=target.get("id"), layer=_draw_layer(target.get("dims")))
    return True


_DEFAULT_CONSUME_ANGLE = consume_angle
BATCH_CONSUME_RPC = "deskcore_consume_angles"


def _consume_angles_pure_store(
    sb,
    project_id: str,
    pending: list[tuple[int, dict]],
    *,
    user_id: str | None,
    out: list[dict | None],
    done_pos: set[int],
) -> None:
    """RPC 未部署时的纯 PostgREST 批量读 + 按行 CAS 更新路径(异常时仅对未完成项退回逐篇 consume_angle, 不重放已成功项)。"""
    safe_keys = sorted({
        str(it.get("angle_key") or "")
        for _pos, it in pending
        if _LEDGER_LOOKUP_KEY.fullmatch(str(it.get("angle_key") or ""))
    })
    # 不合法形状的 key 台账里不可能存在(见 _LEDGER_LOOKUP_KEY 说明), 0 次查询直接标未销
    for pos, it in pending:
        akey = str(it.get("angle_key") or "")
        vid = str(it.get("version_id") or "")
        if not akey or not vid or not _LEDGER_LOOKUP_KEY.fullmatch(akey):
            if akey:
                logger.warning(
                    "angle %s (project=%s) had no unconsumed ledger row to mark; "
                    "cross-batch avoidance will not see it as used", akey, project_id)
            out[pos] = {
                "idx": int(it.get("idx", pos)),
                "angle_key": akey,
                "version_id": vid,
                "consumed": False,
                "id": None,
                "layer": None,
            }
            done_pos.add(pos)

    rem = [(pos, it) for pos, it in pending if pos not in done_pos]
    if not rem:
        return

    try:
        rows: list[dict] = []
        for k_chunk in db._in_chunks(safe_keys, 100):
            cap = max(199, len(k_chunk) * 10 - 1)
            part = (sb.table("angle_ledger").select("id, angle_key, drawn_by, drawn_at, dims")
                      .eq("project_id", project_id).in_("angle_key", k_chunk)
                      .is_("consumed_version_id", "null")
                      .order("drawn_at", desc=False).order("id", desc=False)
                      .range(0, cap).execute()).data or []
            rows.extend(part)
    except Exception:
        logger.warning("batch angle lookup failed (project=%s), falling back to per-item consume_angle",
                       project_id, exc_info=True)
        for pos, it in rem:
            if pos in done_pos:
                continue
            hit: dict = {}
            akey = str(it.get("angle_key") or "")
            vid = str(it.get("version_id") or "")
            ok = consume_angle(sb, project_id, akey, vid, user_id=user_id, row=hit)
            out[pos] = {
                "idx": int(it.get("idx", pos)),
                "angle_key": akey,
                "version_id": vid,
                "consumed": ok,
                "id": hit.get("id") if ok else None,
                "layer": hit.get("layer") if ok else None,
            }
            done_pos.add(pos)
        return

    # 极简替身若没回 angle_key 字段, 退回逐篇以保持与旧假件完全兼容
    if rows and any("angle_key" not in r for r in rows):
        for pos, it in rem:
            if pos in done_pos:
                continue
            hit = {}
            akey = str(it.get("angle_key") or "")
            vid = str(it.get("version_id") or "")
            ok = consume_angle(sb, project_id, akey, vid, user_id=user_id, row=hit)
            out[pos] = {
                "idx": int(it.get("idx", pos)),
                "angle_key": akey,
                "version_id": vid,
                "consumed": ok,
                "id": hit.get("id") if ok else None,
                "layer": hit.get("layer") if ok else None,
            }
            done_pos.add(pos)
        return

    by_key: dict[str, list[dict]] = {}
    for r in rows:
        by_key.setdefault(str(r.get("angle_key") or ""), []).append(r)

    def _find_already_consumed(akey: str, vid: str) -> dict | None:
        try:
            arows = (sb.table("angle_ledger")
                       .select("id, angle_key, consumed_version_id, dims")
                       .eq("project_id", project_id)
                       .eq("angle_key", akey)
                       .eq("consumed_version_id", vid)
                       .limit(1).execute()).data or []
            for ar in arows:
                if (isinstance(ar, dict)
                        and str(ar.get("angle_key") or "") == akey
                        and str(ar.get("consumed_version_id") or "") == vid):
                    return ar
        except Exception:
            logger.debug("idempotent angle lookup failed (project=%s, key=%s)", project_id, akey, exc_info=True)
        return None

    now_s = iso_now()
    for pos, it in rem:
        if pos in done_pos:
            continue
        akey = str(it.get("angle_key") or "")
        vid = str(it.get("version_id") or "")
        pool = by_key.get(akey) or []
        mine_idx = next((j for j, r in enumerate(pool) if user_id and r.get("drawn_by") == user_id), None)
        if not pool or mine_idx is None:
            already = _find_already_consumed(akey, vid)
            if already is not None:
                out[pos] = {
                    "idx": int(it.get("idx", pos)),
                    "angle_key": akey,
                    "version_id": vid,
                    "consumed": True,
                    "id": already.get("id"),
                    "layer": _draw_layer(already.get("dims")),
                }
                done_pos.add(pos)
                continue
        if not pool:
            logger.warning(
                "angle %s (project=%s) had no unconsumed ledger row to mark; "
                "cross-batch avoidance will not see it as used", akey, project_id)
            out[pos] = {
                "idx": int(it.get("idx", pos)),
                "angle_key": akey,
                "version_id": vid,
                "consumed": False,
                "id": None,
                "layer": None,
            }
            done_pos.add(pos)
            continue

        pick_idx = mine_idx if mine_idx is not None else 0
        target = pool.pop(pick_idx)
        if mine_idx is None and user_id:
            logger.info("angle %s (project=%s) 销的是别人抽的那一行(%s) —— 坐标转交, "
                        "不是本人发的牌", akey, project_id, target.get("drawn_by"))
        try:
            res = (sb.table("angle_ledger")
                     .update({"consumed_version_id": vid, "consumed_at": now_s})
                     .eq("id", target["id"])
                     .is_("consumed_version_id", "null").execute())
        except Exception:
            logger.exception("mark angle consumed failed: %s", akey)
            out[pos] = {
                "idx": int(it.get("idx", pos)),
                "angle_key": akey,
                "version_id": vid,
                "consumed": False,
                "id": None,
                "layer": None,
            }
            done_pos.add(pos)
            continue

        if not (res.data or []):
            # 该行刚被并发抢先销掉: 仅对当前这一条走单条重查尝试替补未销行, 已成功的绝不重放
            hit = {}
            ok = consume_angle(sb, project_id, akey, vid, user_id=user_id, row=hit)
            out[pos] = {
                "idx": int(it.get("idx", pos)),
                "angle_key": akey,
                "version_id": vid,
                "consumed": ok,
                "id": hit.get("id") if ok else None,
                "layer": hit.get("layer") if ok else None,
            }
            done_pos.add(pos)
            continue

        out[pos] = {
            "idx": int(it.get("idx", pos)),
            "angle_key": akey,
            "version_id": vid,
            "consumed": True,
            "id": target.get("id"),
            "layer": _draw_layer(target.get("dims")),
        }
        done_pos.add(pos)


def consume_angles(sb, project_id: str, items: list[dict],
                   *, user_id: str | None = None) -> list[dict]:
    """按批将角度台账标为已消耗, 逐篇返回结构化回执:
    ``[{"idx", "angle_key", "version_id", "consumed", "id", "layer"}, ...]``。

    保留本人角度优先、同 key 多篇按序逐行消耗、超时重试同 version_id 幂等;
    若单测 monkeypatch 了 ``store.consume_angle``、仅单篇、或 ``028`` RPC 未部署/中途失败,
    自动切回纯 PostgREST / 逐篇路径且**绝不重放已成功条目**。
    """
    if not items:
        return []

    if consume_angle is not _DEFAULT_CONSUME_ANGLE or len(items) == 1:
        res_single: list[dict] = []
        for pos, it in enumerate(items):
            hit: dict = {}
            akey = str(it.get("angle_key") or "")
            vid = str(it.get("version_id") or "")
            ok = bool(akey and vid and consume_angle(sb, project_id, akey, vid, user_id=user_id, row=hit))
            res_single.append({
                "idx": int(it.get("idx", pos)),
                "angle_key": akey,
                "version_id": vid,
                "consumed": ok,
                "id": hit.get("id") if ok else None,
                "layer": hit.get("layer") if ok else None,
            })
        return res_single

    out: list[dict | None] = [None] * len(items)
    done_pos: set[int] = set()
    rpc_payload: list[dict] = []
    for pos, it in enumerate(items):
        akey = str(it.get("angle_key") or "")
        vid = str(it.get("version_id") or "")
        if not akey or not vid:
            out[pos] = {
                "idx": int(it.get("idx", pos)),
                "angle_key": akey,
                "version_id": vid,
                "consumed": False,
                "id": None,
                "layer": None,
            }
            done_pos.add(pos)
        else:
            rpc_payload.append({"idx": pos, "angle_key": akey, "version_id": vid})

    if rpc_payload and hasattr(sb, "rpc"):
        try:
            rpc_rows = (sb.rpc(BATCH_CONSUME_RPC, {
                "_project_id": project_id,
                "_user_id": user_id,
                "_items": rpc_payload,
            }).execute()).data or []
            for r in rpc_rows:
                pos = r.get("idx")
                if not isinstance(pos, int) or not (0 <= pos < len(items)) or pos in done_pos:
                    continue
                it = items[pos]
                akey = str(it.get("angle_key") or "")
                vid = str(it.get("version_id") or "")
                ok = bool(r.get("consumed"))
                drawn_by = r.get("drawn_by")
                if not ok:
                    logger.warning(
                        "angle %s (project=%s) had no unconsumed ledger row to mark; "
                        "cross-batch avoidance will not see it as used", akey, project_id)
                elif user_id and drawn_by and str(drawn_by) != str(user_id) and not r.get("reused_same_version"):
                    logger.info("angle %s (project=%s) 销的是别人抽的那一行(%s) —— 坐标转交, "
                                "不是本人发的牌", akey, project_id, drawn_by)
                ly = r.get("layer")
                out[pos] = {
                    "idx": int(it.get("idx", pos)),
                    "angle_key": akey,
                    "version_id": vid,
                    "consumed": ok,
                    "id": r.get("ledger_id") if ok else None,
                    "layer": (ly if ly in vocab.LAYERS else None) if ok else None,
                }
                done_pos.add(pos)
        except Exception as exc:
            if not rpc_missing(exc):
                logger.warning("deskcore_consume_angles RPC failed (project=%s), falling back for %d remaining items: %s",
                               project_id, len(items) - len(done_pos), f"{type(exc).__name__}: {exc}"[:200])

    remaining = [(pos, items[pos]) for pos in range(len(items)) if pos not in done_pos]
    if remaining:
        _consume_angles_pure_store(sb, project_id, remaining, user_id=user_id, out=out, done_pos=done_pos)

    return [
        r if r is not None else {
            "idx": int(items[pos].get("idx", pos)),
            "angle_key": str(items[pos].get("angle_key") or ""),
            "version_id": str(items[pos].get("version_id") or ""),
            "consumed": False,
            "id": None,
            "layer": None,
        }
        for pos, r in enumerate(out)
    ]


# 送去台账查状态的 key 只收这种形状(W-31)。postgrest-py 的 in_() 遇到 , : ( ) 只给值套一层双引号, 不转义里面的
# " 和 \ —— 模型编出来的 key 什么字符都可能有, 一个坏 key 就让整条查询报错。台账里的 key 全是
# fingerprint.angle_key 出来的 20 位十六进制(10-27 查生产库 1,619 行无一例外), 不是这个形状的本来就不可能在台账里。
_LEDGER_LOOKUP_KEY = re.compile(r"[0-9A-Za-z_\-]{1,64}")

ANGLE_KEY_UNKNOWN = "unknown"   # 本项目台账里没有这个 key: 模型自己编的、抄错的
ANGLE_KEY_USED = "used"         # 有, 但每一行都已经销给了别的版本: 一个 key 给了两篇
ANGLE_KEY_OPEN = "open"         # 还有没销账的行: 没销成是并发 / 查询出错, 不是 key 的问题
# 本项目台账里没有、形状却是发牌发出来的那种(20 位十六进制)的, core 再细分(W-31 复审, 10-27 查生产库近 60 天 48 条
# 对不上的里 15 条是这种形状: 7 条是同一个人在别的项目抽的牌, 8 条哪个台账都没有)。angle_key_states 本身不出这两种。
ANGLE_KEY_OTHER_PROJECT = "other_project"   # 调用者自己在别的项目抽的牌: 稿子多半存错了项目
ANGLE_KEY_NOT_IN_LEDGER = "not_in_ledger"   # 哪个台账都没有: 多半是发牌时台账没写进去(record_draw 失败只记日志)


def angle_key_states(sb, project_id: str, keys) -> dict[str, str] | None:
    """这几个 angle_key 在本项目台账里是什么状态: ``{key: unknown | used | open}``(W-31, 2026-10-27)。

    只在 ``consume_angle`` 没销成的那几条上调, 一次查询。``consume_angle`` 找不到行只回 False + 一行 warning,
    分不清是 key 写错了还是被并发抢先 —— 10-26 SPX 19 篇带的 key 一条都不在台账里(7~8 位带下划线的编号、
    53 位的长串), 回包只说「销账少了几个」, 写手那边的 AI 不知道自己的 key 是错的。

    查询失败回 None(调用方当作分不清, 照旧笼统地报); 不抛。"""
    want = list(dict.fromkeys(str(k) for k in (keys or []) if k))
    states = {k: ANGLE_KEY_UNKNOWN for k in want}
    lookup = [k for k in want if _LEDGER_LOOKUP_KEY.fullmatch(k)]
    if not lookup:
        return states
    try:
        rows = _paged(lambda off, lim: (
            sb.table("angle_ledger").select("angle_key, consumed_version_id")
              .eq("project_id", project_id).in_("angle_key", lookup)
              .order("id").range(off, off + lim - 1)))
    except Exception:
        logger.exception("angle key states lookup failed (project=%s)", project_id)
        return None
    for r in rows:
        k = r.get("angle_key")
        if k not in states:
            continue
        if r.get("consumed_version_id") is None:
            states[k] = ANGLE_KEY_OPEN
        elif states[k] == ANGLE_KEY_UNKNOWN:
            states[k] = ANGLE_KEY_USED
    return states


def angle_keys_drawn_elsewhere(sb, project_id: str, user_id, keys) -> dict[str, str] | None:
    """这几个 key 是不是调用者【自己】在别的项目抽的牌: ``{key: 那个项目的 id}``(W-31 复审, 2026-10-27)。

    只在本项目台账里没有、形状又是发牌发出来的那种 key 上调(core 先筛), 一次查询。只看 ``drawn_by = 调用者``:
    别人在别的项目抽过什么不归这里说。``angle_ledger`` 只有 (project_id, angle_key) 的索引, 这条按 angle_key 跨项目查
    走不上它; 台账只有几千行、这条又只在 key 对不上时才跑, 不为它加索引。

    查询失败回 None(调用方当作分不清); 不抛。"""
    want = [k for k in dict.fromkeys(str(k) for k in (keys or []) if k) if _LEDGER_LOOKUP_KEY.fullmatch(k)]
    if not want or not user_id:
        return {}
    try:
        rows = _paged(lambda off, lim: (
            sb.table("angle_ledger").select("angle_key, project_id")
              .in_("angle_key", want).eq("drawn_by", str(user_id)).neq("project_id", project_id)
              .order("id").range(off, off + lim - 1)))
    except Exception:
        logger.exception("angle keys drawn elsewhere lookup failed (project=%s)", project_id)
        return None
    out: dict[str, str] = {}
    for r in rows:
        k = r.get("angle_key")
        if k in want and k not in out and r.get("project_id") and str(r["project_id"]) != str(project_id):
            out[k] = str(r["project_id"])
    return out


# ── angle cards v2: 发牌前在 Python 里看一眼台账(§2.6 L1–L5) ──────────────────────────────────
# RPC 只按 angle_key 挡「写过的(avoid_days 内)」和「一天内抽了没写的」; v2 还要挡「30 天内抽过的任何一行」、按形状降温、
# 参考帖冷却 —— 这些都要台账的 dims(含 _draw)。每次发牌现读一次, 不缓存: 两个队友前后脚发牌, 缓存会让后一个看不到前一个。
LEDGER_WINDOW_CAP = 2000
_LEDGER_WINDOW_COLS = "id, angle_key, dims, drawn_by, drawn_at, consumed_at, consumed_version_id"


def ledger_window(sb, project_id: str, days: int, cap: int = LEDGER_WINDOW_CAP) -> list[dict] | None:
    """这个项目近 ``days`` 天【抽过】的台账行, 加上更早抽、但这 ``days`` 天里【写掉】的那几行; 新抽的在前, 最多 ``cap`` 行。
    dims 原样(带 ``_draw``) —— 这是给发牌策略自己看的, 不给模型。

    两次简单查询, 不用 ``or=(drawn_at.gte…,consumed_at.gte…)``: 时间戳里的 ``+`` ``:`` ``.`` 在 PostgREST 的
    or 语法里都要转义, 写错了是整条 400; 第二次只取「抽得早、写得近」的那一小撮, 按 id 去重合并。

    读失败回 None(调用方退回只靠 RPC 挡 exact key, 记 ``dd="rpc_only"``); 不抛。"""
    since = iso_ago(max(int(days), 1))
    cap = max(int(cap), 1)
    try:
        drawn = _paged(lambda off, lim: (
            sb.table("angle_ledger").select(_LEDGER_WINDOW_COLS)
              .eq("project_id", project_id).gte("drawn_at", since)
              .order("drawn_at", desc=True).order("id", desc=True)
              .range(off, off + lim - 1)), hard_cap=cap)
        late = _paged(lambda off, lim: (
            sb.table("angle_ledger").select(_LEDGER_WINDOW_COLS)
              .eq("project_id", project_id).gte("consumed_at", since).lt("drawn_at", since)
              .order("consumed_at", desc=True).order("id", desc=True)
              .range(off, off + lim - 1)), hard_cap=cap)
    except Exception as exc:                            # noqa: BLE001 — 发牌照发, RPC 兜着 exact key
        logger.warning("ledger window read failed (project=%s): %s", project_id,
                       f"{type(exc).__name__}: {exc}"[:200])
        return None
    floor = _ts(since)
    out: list[dict] = []
    seen: set = set()
    for r in drawn + late:
        rid = r.get("id")
        if rid in seen:
            continue                                    # 翻页途中有人发牌, offset 会错开一行: 按 id 去重
        seen.add(rid)
        drawn_at, consumed_at = _ts(r.get("drawn_at")), _ts(r.get("consumed_at"))
        # 服务端已经按窗口筛过, 这里再核一遍(老行 / 假件里时间可能是 NULL)
        if (drawn_at is not None and drawn_at >= floor) or (consumed_at is not None and consumed_at >= floor):
            out.append(r)
    if len(drawn) >= cap:
        logger.warning("ledger window hit the cap (project=%s, days=%s, cap=%d): older draws are not seen by the "
                       "Python dedup layers", project_id, days, cap)
    return out[:cap]


def _draw_layer(dims) -> str | None:
    """台账 dims 的 _draw.ly(写手点名的贴型代号 P / T / Q / J, 2026-11-03); 没有 / 认不出回 None。"""
    d = dims.get("_draw") if isinstance(dims, dict) else None
    ly = d.get("ly") if isinstance(d, dict) else None
    return ly if ly in vocab.LAYERS else None


def ledger_dims_for(sb, project_id: str, key: str) -> dict | None:
    """本项目台账里 ``key`` 这张牌的四个主维度(最近抽的那一行; 去掉 ``_draw`` 这类下划线键)。写手点名「再写一次这个
    角度」(``repeat_of``, §2.9)时用: key 必须是本项目台账里有的, 才按同样的四个维度再发一行。
    那一行标了贴型的(_draw.ly)另带 ``"_draw": {"ly": 代号}``, 重发的那张跟着原来那张卡(drawpolicy.repeat_candidates);
    没标的回包和原来一样只有四个键。

    没有这一行、key 形状不对、或者读失败, 都回 None —— 调用方一律当成「不能重发」, 报错、什么都不写; 不抛。"""
    k = str(key or "")
    if not _LEDGER_LOOKUP_KEY.fullmatch(k):
        return None
    try:
        rows = (sb.table("angle_ledger").select("angle_key, dims, drawn_at")
                  .eq("project_id", project_id).eq("angle_key", k)
                  .order("drawn_at", desc=True).limit(1).execute()).data or []
    except Exception as exc:                            # noqa: BLE001
        logger.warning("ledger dims lookup failed (project=%s, key=%s): %s", project_id, k,
                       f"{type(exc).__name__}: {exc}"[:200])
        return None
    if not rows or rows[0].get("angle_key") != k or not isinstance(rows[0].get("dims"), dict):
        return None
    out = public_dims(rows[0]["dims"])
    ly = _draw_layer(rows[0]["dims"])
    if ly:
        out["_draw"] = {"ly": ly}       # 贴型(2026-11-03): 重发带原来那张卡的; 下划线键, 给模型之前 public_dims 照样剥掉
    return out


def ledger_repeat_source(sb, project_id: str, key: str) -> dict | None:
    """``repeat_of``(§2.9)要知道的两样: ``{"dims": 本项目台账里 key 最近那一行的四个主维度(同 ledger_dims_for),
    "open": 这个项目里这个 key 还有没有没销账的行(谁抽的都算)}``。

    open 为什么要看(review round 2 on aw#140): 还挂着一张没用的时候再插一行, 存档时 ``consume_angle`` 销的是最早那一行
    —— 销掉的是原来那张, 重写的那张一直挂着, 重写那篇的结果也记到原来那张的来源上。调用方见到 open 就不重发。

    没有这一行、key 形状不对、任一次读失败都回 None(调用方当成「不能重发」, 报错、什么都不写); 不抛。"""
    dims = ledger_dims_for(sb, project_id, key)
    if dims is None:
        return None
    try:
        open_rows = (sb.table("angle_ledger").select("id")
                       .eq("project_id", project_id).eq("angle_key", str(key))
                       .is_("consumed_version_id", "null").limit(1).execute()).data or []
    except Exception as exc:                            # noqa: BLE001
        logger.warning("ledger open-row lookup failed (project=%s, key=%s): %s", project_id, key,
                       f"{type(exc).__name__}: {exc}"[:200])
        return None
    return {"dims": dims, "open": bool(open_rows)}


LAYER_LOOKUP_CHUNK = 100


def ledger_layers(sb, project_id: str, keys) -> dict[str, str] | None:
    """这几个 angle_key 在本项目台账里标的贴型: ``{key: 代号}``(每个 key 取最近抽的那一行; 那一行没标的不在里面)。
    score_drafts 查规则时按稿子带的 angle_key 找它那张卡的贴型(带方向的规则跟着贴型走, 2026-11-03)。

    形状不对的 key 不查(同 angle_key_states)。读失败回 None(调用方当作这批都没有贴型, 照原来的方向闸查); 不抛。"""
    want = [k for k in dict.fromkeys(str(k) for k in (keys or []) if k) if _LEDGER_LOOKUP_KEY.fullmatch(k)]
    if not want:
        return {}
    best: dict[str, tuple[str, str | None]] = {}
    try:
        for i in range(0, len(want), LAYER_LOOKUP_CHUNK):
            chunk = want[i:i + LAYER_LOOKUP_CHUNK]
            rows = _paged(lambda off, lim, chunk=chunk: (
                sb.table("angle_ledger").select("angle_key, dims, drawn_at")
                  .eq("project_id", project_id).in_("angle_key", chunk)
                  .order("id").range(off, off + lim - 1)))
            for r in rows:
                k = r.get("angle_key")
                at = str(r.get("drawn_at") or "")
                if k in want and (k not in best or at >= best[k][0]):
                    best[k] = (at, _draw_layer(r.get("dims")))
    except Exception as exc:                            # noqa: BLE001
        logger.warning("ledger layers lookup failed (project=%s): %s", project_id,
                       f"{type(exc).__name__}: {exc}"[:200])
        return None
    return {k: ly for k, (_at, ly) in best.items() if ly}


def layer_cards_since(sb, project_ids: list[str], layer: str, since: str, held_since: str) -> tuple[int, int] | None:
    """这几个写作台项目里标了 ``layer`` 这种贴的牌: ``(since 以后写成了几张, 还占着几张)``(2026-12-31, opsgoals.py)。

    写成了按 ``consumed_at`` 算, 不看哪天抽的: 上一期抽、这一期才写的也是这一期写成的(Codex review on aw#250)。还占着 =
    ``held_since`` 以后抽、还没写。都翻到底: 这是总数, 截了就永远「还差几篇」。两次简单查询, 不用 or(理由见 ledger_window)。
    读失败回 None, 不抛; 日志只有错误类型和错误码。"""
    def rows(narrow):
        return _paged(lambda off, lim: (
            narrow(sb.table("angle_ledger").select("id, consumed_version_id")
                     .in_("project_id", list(project_ids)).eq("dims->_draw->>ly", layer))
            .order("id").range(off, off + lim - 1)))
    try:
        written = rows(lambda q: q.gte("consumed_at", since))
        held = rows(lambda q: q.is_("consumed_version_id", "null").gte("drawn_at", held_since))
    except Exception as exc:                            # noqa: BLE001 — 数不成就不自动排, 发牌照发
        logger.warning("layer cards count failed (projects=%d): %s %s", len(project_ids), type(exc).__name__,
                       getattr(exc, "code", "") or "")
        return None
    done = {r.get("id") for r in written if r.get("consumed_version_id")}
    return len(done), len({r.get("id") for r in held} - done)


def _consumed_layers(sb, project_id: str, vids: list[str]) -> tuple[dict[str, str], set[str]]:
    """台账里销给这几版的行: (``{version_id: 贴型代号}``(那一行标了贴型的), 销过牌的 version_id(标没标都算))。读失败上抛。"""
    out: dict[str, str] = {}
    consumed: set[str] = set()
    for i in range(0, len(vids), LAYER_LOOKUP_CHUNK):
        chunk = vids[i:i + LAYER_LOOKUP_CHUNK]
        rows = (sb.table("angle_ledger").select("consumed_version_id, dims")
                  .eq("project_id", project_id).in_("consumed_version_id", chunk).execute()).data or []
        for r in rows:
            vid = str(r.get("consumed_version_id") or "")
            if not vid:
                continue
            consumed.add(vid)
            ly = _draw_layer(r.get("dims"))
            if ly:
                out[vid] = ly
    return out, consumed


def _lineage_layers(sb, project_id: str, vids: list[str]) -> tuple[dict[str, str], set[str]]:
    """自己没销过牌的几版(改稿重存的新版): 同一篇稿子(versions.item_id)别的版本销的那张卡的贴型(Codex review on aw#141)。
    归属同 items_for_versions(``items!inner → batches!inner`` 再 ``.eq`` 上 project_id): 别的项目的版本查不出 item, 也就
    没有这一步。一篇稿子有几版销过牌的(不该有: 改稿重存不销牌), 取版本号最小的那一版 —— 那张卡标没标贴型都是它。

    回 (``{version_id: 贴型代号}``(那张卡标了贴型的), 同一篇稿子有别的版本销过牌的 version_id(那张卡标没标都算: 这几版
    的贴型就是那张卡的, 不再按 key 找))。读失败上抛。"""
    items = items_for_versions(sb, project_id, vids)
    by_item: dict[str, list[str]] = {}
    for vid in vids:
        hit = items.get(vid)
        if hit and hit.get("item_id"):
            by_item.setdefault(str(hit["item_id"]), []).append(vid)
    if not by_item:
        return {}, set()
    siblings = version_ids_of_items(sb, sorted(by_item))
    order: dict[str, tuple[str, int]] = {}
    for item_id, vs in siblings.items():
        if str(item_id) not in by_item:
            continue
        for v in vs:
            order[str(v["id"])] = (str(item_id), int(v.get("version_num") or 0))
    sib_ids = sorted(v for v in order if v not in vids)
    if not sib_ids:
        return {}, set()
    layers, consumed = _consumed_layers(sb, project_id, sib_ids)
    first: dict[str, tuple[int, str, str | None]] = {}
    for sid in consumed:
        if sid not in order:
            continue
        item_id, num = order[sid]
        if item_id not in first or (num, sid) < first[item_id][:2]:
            first[item_id] = (num, sid, layers.get(sid))
    out = {vid: first[item_id][2] for item_id, vs in by_item.items()
           if item_id in first and first[item_id][2] for vid in vs}
    settled = {vid for item_id, vs in by_item.items() if item_id in first for vid in vs}
    return out, settled


def _settled_layers(sb, project_id: str, vids: list[str]) -> tuple[dict[str, str], set[str]]:
    """台账里定得下来的那几版: 自己销过牌的(销给它的那一行), 自己没销过、同一篇稿子别的版本销过的(_lineage_layers)。
    回 (``{version_id: 贴型代号}``(那张卡标了贴型的), 定下来了的 version_id(那张卡标没标都算))。读失败上抛。"""
    out, own = _consumed_layers(sb, project_id, vids)
    never = [v for v in vids if v not in own]
    lineage: set[str] = set()
    if never:
        got, lineage = _lineage_layers(sb, project_id, never)
        out.update(got)
    return out, own | lineage


def resolve_version_layers(sb, project_id: str, version_ids) -> tuple[dict[str, str], set[str]] | None:
    """这几版稿子的贴型, 连同哪几版是台账里那张卡定下来的: ``({version_id: 代号}, {定下来了的 version_id})``。

    先找台账里销给它的那一行(consumed_version_id); 自己没销过牌的(改稿重存的新版不销牌)找同一篇稿子别的版本销的那一行
    (_lineage_layers, Codex review on aw#141: 那个 key 后来被 repeat_of 换了贴型重发过的话, 按 key 找到的是重发那张)。
    这两步找到了那张卡就定了 —— 卡没标贴型也定了(没标就是没标, 不在 dict 里, 但在定下来的那一组里): 贴型上线之前抽的牌
    都没标, 那个 key 后来被 repeat_of 标上贴型重发, 按 key 找到的是重发那张, 原来那篇和它的改稿不能跟着它换方向。
    两步都找不到的(没销过牌、同一篇稿子也没有)才按指纹行记的 angle_key 找那张卡(ledger_layers), 这几版不算定下来了。

    任一次读失败回 None(调用方照原来的方向闸查); 不抛。"""
    vids = list(dict.fromkeys(str(v) for v in (version_ids or []) if v))
    if not vids:
        return {}, set()
    try:
        out, settled = _settled_layers(sb, project_id, vids)
        rest = [v for v in vids if v not in settled]
        keys: dict[str, str] = {}
        for i in range(0, len(rest), LAYER_LOOKUP_CHUNK):
            chunk = rest[i:i + LAYER_LOOKUP_CHUNK]
            rows = (sb.table("draft_fingerprints").select("version_id, angle_key, created_at")
                      .eq("project_id", project_id).in_("version_id", chunk).execute()).data or []
            for r in sorted(rows, key=lambda r: str(r.get("created_at") or "")):
                vid, k = str(r.get("version_id") or ""), r.get("angle_key")
                if vid and k and vid not in keys:
                    keys[vid] = str(k)
    except Exception as exc:                            # noqa: BLE001
        logger.warning("version layers lookup failed (project=%s): %s", project_id,
                       f"{type(exc).__name__}: {exc}"[:200])
        return None
    if keys:
        by_key = ledger_layers(sb, project_id, sorted(set(keys.values())))
        if by_key is None:
            return None
        out.update({vid: by_key[k] for vid, k in keys.items() if k in by_key})
    return out, settled


def version_layers(sb, project_id: str, version_ids) -> dict[str, str] | None:
    """这几版稿子的贴型: ``{version_id: 代号}``(resolve_version_layers 的第一项)。check_rules 只拿到 version_id: 先找
    台账里销给它的那一行, 自己没销过牌的找同一篇稿子别的版本销的那一行 —— 找到了就是它, 那张卡没标贴型就是没标(不再按
    key 找: 那个 key 后来被 repeat_of 换了贴型重发过的话, 按 key 找到的是重发那张); 两步都找不到的才按指纹行记的
    angle_key 找那张卡(ledger_layers)。没标贴型的不在里面。任一次读失败回 None(调用方照原来的方向闸查); 不抛。"""
    got = resolve_version_layers(sb, project_id, version_ids)
    return None if got is None else got[0]


# ── 成稿指纹库 ────────────────────────────────────────────────────────────

PAGE = 1000        # PostgREST 默认 max-rows, 见下方说明


def _paged(build, *, page: int = PAGE, hard_cap: int | None = None, stop=None) -> list[dict]:
    """按 offset 翻页拉全一个查询的结果(审计 COR-005 / COR-006)。

    ``build(offset, limit)`` 必须**每次从 sb.table(...) 重新构造** query ——
    postgrest-py 复用同一个 builder 时 ``.order()`` 会追加、``.range()`` 的偏移
    会叠加(db.py 的 list_items_for_batches 回归用例专门盯着这一点)。

    ⚠️ 终止判据是【空页】而不是【短页】。PostgREST 的 ``db-max-rows`` 会把请求
    钳短: 服务端上限低于 ``page`` 时**每一页都是短页**, 但后面明明还有行 ——
    按短页收工就是又一次静默截断, 正是本函数要根治的东西
    (db.py:1657-1665 为同一个坑留过完整说明)。代价只是末尾多发一次拿到空页
    的请求。

    offset 按【实收行数】前进, 不是按 ``page``: 服务端钳短时按 page 跳会直接
    漏掉中间那一段。

    ``hard_cap`` 非空时最多取这么多行(调用方的上界), 到顶即停。
    ``stop`` 非空时每发一页之前问一句, 回真就抛 TimeoutError(见 _halt), 不发这一页。
    """
    return [r for pg in _paged_iter(build, page=page, hard_cap=hard_cap, stop=stop) for r in pg]


def _paged_iter(build, *, page: int = PAGE, hard_cap: int | None = None, stop=None):
    """``_paged`` 的生成器形态: 逐页 yield, 调用方处理完一页就能让它被回收。

    审计 ROB-011: 回填原来先把【全部】历史成稿(全文 + 768 维向量)攒成一个列表
    再分块处理 —— 5000 条 × 768 个 Python float ≈ 三四百 MB 峰值, 容器 OOM
    重启, 而回填是"部署后每个项目必跑一次"的动作。逐页消费之后峰值只和
    ``page`` 有关, 与项目历史多大无关。
    """
    taken = 0
    offset = 0
    while True:
        want = page if hard_cap is None else min(page, hard_cap - taken)
        if want <= 0:
            return
        _halt(stop)
        rows = build(offset, want).execute().data or []
        if not rows:
            return
        taken += len(rows)
        offset += len(rows)
        yield rows


def fingerprints(sb, project_id: str, limit: int = 4000, *, vectors: bool = True) -> tuple[list[dict], bool]:
    """项目【全量】历史指纹。返回 (rows, truncated)。

    ``vectors=False``(2026-10-30): 不拉标题向量那两列(``title_embedding`` 为 None)。只给 check_drafts 改稿排除旧版
    那条路用 —— 只需要重比四字串时, 768 维的向量是这一次读里最重的那部分, 不比就不拉。

    ⚠️ 故意不吞异常: 查重是硬闸, 读不到历史就不能放行。这是 deskcore 里唯一
    不 fail-open 的路径(其余读类工具出错返回可用结构不阻塞写稿)。

    ⚠️ 必须【翻页】而不是 .limit(4000)。PostgREST 的 max-rows 默认 1000, 超过
    的部分**静默截断**(db.py:1396-1404 已经为此踩过一次坑)。项目一旦攒过
    1000 条指纹, check_drafts 就只拿到最新的 1000 条、却照旧报 history_size
    说自己比了全量 —— 老稿子的重复从此原样放行, 而"比对全量历史"正是这套东西
    相对老工作台的核心卖点。(codex review)

    排序必须带 id 做次级键: 指纹是【整块 insert】的(commit/backfill 都成批写),
    同一批的 created_at 完全相同。只按 created_at 排, 翻页时同值行的相对顺序
    没有保证 —— 会漏行也会重复行, 而且不报错。
    """
    # ⚠️ ``embedding_model`` 必须取出来。这一列不是元数据装饰 —— 它是**比对的
    # 前置条件**: 跨模型算余弦出来的数是垃圾, 而且【不报错】。取不到它, 调用方
    # 就没法把老模型的行排除掉, 一次换模型能让硬闸安静地失灵。
    # (codex review · #65 P1; 001 的 COMMENT 早就写了这一列的用途, 只是从来
    #  没有任何代码真的用过它 —— 又一次"写着已经有了, 实际没有"。)
    cols = ("id, title, opening, title_embedding, embedding_model, "
            "opening_hash, ngram_hashes, created_at")
    if not vectors:
        cols = "id, title, opening, opening_hash, ngram_hashes, created_at"
    rows: list[dict] = []
    truncated = False
    while len(rows) < limit:
        start = len(rows)
        end = min(start + PAGE, limit) - 1
        res = (sb.table("draft_fingerprints")
                 .select(cols)
                 .eq("project_id", project_id)
                 .order("created_at", desc=True)
                 .order("id", desc=True)
                 .range(start, end).execute())
        page = res.data or []
        rows.extend(page)
        # 审计 COR-008: 判据必须是【空页】而不是【短页】。服务端 db-max-rows
        # 低于 PAGE 时**每一页都是短页**, 按短页收工就只拿到第一页 —— 而
        # check_drafts 照旧报 history_size, "比对全量历史" 变成假话。
        # (本函数的 offset 本来就按 len(rows) 前进, 钳短不会漏中间那段。)
        if not page:
            break                      # 取完了
    else:
        # 没 break = 撞到 limit。再探一行, 确认后面是不是还有。
        probe = (sb.table("draft_fingerprints").select("id")
                   .eq("project_id", project_id)
                   .order("created_at", desc=True).order("id", desc=True)
                   .range(limit, limit).execute())
        truncated = bool(probe.data)

    for r in rows:
        r["title_embedding"] = db._parse_pgvector(r.get("title_embedding"))
    return rows, truncated


def fingerprints_with_opening(sb, project_id: str, opening_hash: str, *, limit: int) -> list[dict]:
    """开头哈希等于 ``opening_hash`` 的指纹行(``id, title``), 最多 ``limit`` 行。check_drafts 改稿排除旧版时用(2026-10-30):
    旧版有 n 行, 取 n + 1 行就分得清有没有别的稿子撞了同一个开头。故意不吞异常(查重是硬闸)。"""
    if not opening_hash:
        return []
    res = (sb.table("draft_fingerprints").select("id, title")
             .eq("project_id", project_id).eq("opening_hash", opening_hash)
             .limit(limit).execute())
    return res.data or []


def fingerprint_stats(sb, project_id: str, model: str) -> tuple[int, int, int]:
    """(总条数, 有【可用】标题向量的条数, 空标题且没向量的条数) —— 三次 count, 不拉行。

    下推之后 check_drafts 不再把指纹拉进内存, 但它报出去的 summary 仍然要说清
    "比了多少条、其中多少条有向量"。后者尤其不能丢: ``hist_missing_vec > 0``
    正是 semantic_degraded 的判据之一 —— 历史行的 title_embedding 为 NULL 时
    标题语义这一路【实际没跑】, 不说出来调用方会以为全套硬闸都过了
    (core.check_drafts:380-388 为这个坑留过完整说明)。

    ⚠️ **"有向量" 的口径是 "有【本模型】的向量"**, 不是 "这一格非 NULL"。
    换模型之后老行的向量还在, 但它跟新向量算余弦出来的数是垃圾 —— 按非 NULL
    去数, 一个全是老模型行的项目会报 ``history_missing_embedding = 0``,
    于是 ``semantic_degraded`` 是 false, 而标题语义那一路**一条都没真的比**。
    这正好是这个函数存在的理由的反面。(codex review · #65 P1)

    ⚠️ **空标题的行不算"缺向量"**(2026-10-30)。标题是空串的行永远算不出标题向量 —— embed_texts 对空串回 None,
    reembed 也特意不扫它们(fingerprints_needing_vectors 的 ``.neq("title", "")``), 它们没有"补上"这条出口。原来照样
    算进 total - with_vec, 于是一个项目只要补录过一条空标题的帖, 之后**每一次** check_drafts 都报 semantic_degraded,
    写手每批都听一遍「标题语义查重没跑全」(生产上 18 条这样的行里 17 条是补录副本)。所以第三个数单独数出来, 由调用方
    从"缺"里减掉。口径是 ``title = ''`` 且 ``title_embedding IS NULL``: 有标题、没向量的照样算缺(那是真没比), 空标题却
    有向量的(不该有)也不在这里, 不会被减两次。列是 NOT NULL DEFAULT '', 写入的各条路径都先 strip 过, 空标题只有空串
    这一种形态。

    ⚠️ 故意不吞异常, 与 fingerprints 同理: 查重是硬闸, 读不到就不能放行。
    """
    total = (sb.table("draft_fingerprints").select("id", count="exact")
               .eq("project_id", project_id).limit(1).execute()).count or 0
    with_vec = (sb.table("draft_fingerprints").select("id", count="exact")
                  .eq("project_id", project_id)
                  .not_.is_("title_embedding", "null")
                  .eq("embedding_model", model)
                  .limit(1).execute()).count or 0
    untitled = (sb.table("draft_fingerprints").select("id", count="exact")
                  .eq("project_id", project_id)
                  .eq("title", "")
                  .is_("title_embedding", "null")
                  .limit(1).execute()).count or 0
    return int(total), int(with_vec), int(untitled)


def check_drafts_sql(sb, project_id: str, rows: list[dict],
                     contain_min_sample: int | None = None) -> list[dict] | None:
    """四路比对下推到库里(审计 SUP-002 / ROB-004 / ROB-011 / COR-014)。

    ``rows`` = [{opening_hash, ngram_hashes, title_embedding}, ...]，顺序即
    结果的 ``idx``。返回每条的 ``{idx, best_sim, sim_title, best_j, j_title,
    open_exact, open_title, best_c, c_title, c_sample}``；
    RPC 不存在(migrations/004 没跑)时返回 None, 由调用方降级回 Python 路径。

    ⚠️ 后三列(``best_c`` / ``c_title`` / ``c_sample``)是 **migrations/005** 加的
    包含度那一路。只跑过 004 的库回不出这三列 —— 那**不是错误**, 调用方按
    "这一路没跑"处理(``c_sample`` 取不到就是 0, 包含度不发言), 并在 summary 里
    报 ``containment_skipped_warning``。绝不能当成"包含度 = 0 = 没撞车"。

    为什么值得下推: 原来是把整个项目的指纹(4000 行 × 768 维)拉进 Python 再逐对
    算余弦 —— 百 MB 级传输 + 三千万次乘加, 单次数十秒, 且占着 uvicorn 线程池
    的一个槽。三条审计发现(SUP-002 慢 / ROB-011 OOM / ROB-004 线程池饥饿)是
    同一个根因。

    ⚠️ 只有"RPC 不存在"才降级。权限错、参数错、库故障一律上抛 —— 查重是硬闸。

    ⚠️ 签名有两版, 与 ``commit_fingerprints`` 同一套路。``_contain_min_sample``
    是修 Codex 那条 P1 时加的: 样本量必须在**取最大之前**过闸, 而阈值只能在
    fingerprint.py 里定义一处、传下来。只跑过 004 的库没有这个参数, PostgREST
    会报"找不到函数" —— 那不是故障, 所以先按 3 参调, 报找不到再按 2 参试一次,
    两次都找不到才是真的没跑迁移。
    """
    if not rows:
        return []
    base = {"_project_id": project_id, "_rows": rows}
    attempts = []
    if contain_min_sample is not None:
        attempts.append(("005", {**base, "_contain_min_sample": contain_min_sample}))
    attempts.append(("004", base))

    for n, (tag, args) in enumerate(attempts):
        try:
            res = sb.rpc("deskcore_check_drafts", args).execute()
        except Exception as exc:
            if not rpc_missing(exc):
                raise
            if n + 1 < len(attempts):
                logger.warning(
                    "deskcore_check_drafts 没有 migrations/005 那版签名, 回退到 "
                    "2 参旧版 —— 前三路照常, **包含度那一路不发言**"
                    "(短稿照搬长稿在 check 这一关拦不住)。跑 migrations/005 修好。")
                continue
            return None
        else:
            return res.data or []
    return None


def check_drafts_excluding_sql(sb, project_id: str, rows: list[dict], contain_min_sample: int) -> list[dict] | None:
    """四字串、标题语义两路在库里比, 每篇点名不比哪几行(migrations/031, 2026-12-22)。check_drafts 改稿排除旧版时用。

    ``rows`` = [{ngram_hashes, title_embedding, embedding_model, exclude_ids}, ...]; 哪一路不用比就传空。每篇一行
    ``{idx, best_sim, sim_title, best_j, j_title, best_c, c_title, c_sample}``。分数打平取最近存的那条(同 ``fingerprints``
    的排序), 不是标题序 —— 和调用方在 Python 里逐行比出来的是同一条。
    函数不存在(031 没跑)回 None, 由调用方把历史拉回来比; 别的错误一律上抛(查重是硬闸)。"""
    try:
        return sb.rpc("deskcore_check_drafts_excluding",
                      {"_project_id": project_id, "_rows": rows,
                       "_contain_min_sample": contain_min_sample}).execute().data or []
    except Exception as exc:
        if not rpc_missing(exc):
            raise
        return None


def ingest_copy_counts(sb, project_ids: list[str], since: str | None = None,
                       strict: bool = False) -> dict[str, int]:
    """每个项目里有多少 item 是从 TV 补录进来的副本(``batches.params.source == 'ingest'``)。
    ``since`` 给了就只数这之后建的补录批次(漏账灯按窗口数, W-22)。``strict`` 时查失败直接抛 ——
    漏账灯拿它贴原因标签, 按 0 计会把"查不到"说成"飞书里也没有"。

    为什么要单独数 (TV 审计 2026-10-08 B-19): 补录副本 30 天 1,593 条, 比写作台真写的多。
    ``list_projects`` 报的"历史成稿指纹数"把它们一起算了, 模型看到一个项目"有 1,800 条
    积累"以为是写过的稿子, 其实大半是 TV 笔记的影子。这里不改那个数(它就是指纹数, 查重
    口径下是对的), 只把副本数拿出来并排说。

    这个数是**补录进来的 item 数**, 独立于 fingerprint_count (那是 draft_fingerprints 的行数): 补录半途
    失败的副本有 item 没指纹, 会算进这里而不在指纹数里, 所以两个数别相减 (codex review on #93)。

    固定次数的查询(不随项目数增长): batches 按 project_id 批量拉(翻页) + item 计数走 ``batch_item_counts``
    RPC; RPC 没部署 / 失败时**自己翻页数**, 不走 ``db.get_batch_item_counts`` 的退路 —— 那条是裸 ``in_``
    查询, PostgREST 1000 行就静默钳掉, 而这里要数的正是上千条副本的项目 (codex review on #93)。
    查失败按 0 计 —— 这是清单上的提示, 不该让 list_projects 挂掉。
    """
    if not project_ids:
        return {}
    out = {str(pid): 0 for pid in project_ids}
    def _batches(off, lim):
        q = sb.table("batches").select("id, project_id, params").in_("project_id", list(project_ids))
        if since:
            q = q.gte("created_at", since)
        return q.order("id").range(off, off + lim - 1)

    try:
        batches = _paged(_batches)
    except Exception:
        logger.exception("ingest copy counts: batches lookup failed")
        if strict:
            raise
        return out
    ingest = [b for b in batches if is_ingest_batch(b)]
    if not ingest:
        return out
    ids = [b["id"] for b in ingest]
    per_batch: dict[str, int] = {}
    try:
        res = sb.rpc("batch_item_counts", {"batch_ids": ids}).execute()
        for r in (res.data or []):
            if r.get("batch_id"):
                per_batch[str(r["batch_id"])] = int(r.get("total") or 0)
    except Exception:
        try:
            for i in range(0, len(ids), 100):
                part = ids[i:i + 100]
                rows = _paged(lambda off, lim, part=part: (
                    sb.table("items").select("id, batch_id")
                      .in_("batch_id", part)
                      .order("id")
                      .range(off, off + lim - 1)))
                for r in rows:
                    bid = str(r.get("batch_id"))
                    per_batch[bid] = per_batch.get(bid, 0) + 1
        except Exception:
            logger.exception("ingest copy counts: item counts failed")
            if strict:
                raise
            return out
    for b in ingest:
        pid = str(b.get("project_id"))
        if pid in out:
            out[pid] += per_batch.get(str(b["id"]), 0)
    return out


def fingerprint_counts(sb, project_ids: list[str]) -> dict[str, int] | None:
    """一次拿一批项目的指纹条数(审计 SUP-004)。RPC 不存在时返回 None。"""
    if not project_ids:
        return {}
    try:
        res = sb.rpc("deskcore_fingerprint_counts",
                     {"_project_ids": list(project_ids)}).execute()
    except Exception as exc:
        if rpc_missing(exc):
            return None
        logger.exception("fingerprint counts failed")
        return None
    return {str(r["project_id"]): int(r.get("n") or 0) for r in (res.data or [])}


def legacy_versions(sb, project_id: str, limit: int = 5000) -> list[dict]:
    """项目历史成稿(items × versions), 供指纹回填。

    为什么必须有这个: 迁移建的是【空表】, 而 check_drafts 只读这张表, 只有
    commit_drafts 会往里写。也就是说刚上线那天, 号称"比对全量历史"的硬闸
    实际上一条历史都没有 —— 老稿子的重复会原样放行(codex review P1)。

    只取每个 item 的 best/最新版本(与 db.list_example_items 同口径), 因为中间
    的迭代版本不是"发出去的东西", 拿它们当查重基线会误伤后续正常改写。

    ⚠️ 必须翻页(审计 COR-006)。原来是裸 ``.limit(5000)`` —— 而 PostgREST 的
    ``db-max-rows`` 默认 1000, 服务端会把它**静默钳到 1000**。于是回填只覆盖
    最近 1000 条 item, 却报出一个看起来像全量的 total: 更老的稿子从来没进过
    指纹库, 跟它们的重复永远查不出来。而"比对全量历史"正是这套硬闸的卖点。
    ``id`` 做次级排序键: bulk insert 下 created_at 大量并列, 只按它翻页会漏行。
    """
    return [r for pg in legacy_version_pages(sb, project_id, limit=limit) for r in pg]


def legacy_version_pages(sb, project_id: str, limit: int | None = 5000,
                         page: int = PAGE):
    """``legacy_versions`` 的逐页形态(审计 ROB-011)。

    回填该走这个: 一页处理完就丢, 内存峰值只跟 ``page`` 有关。攒成一个大列表
    的话, 5000 条历史成稿的全文 + 每条 768 个 Python float 会同时在内存里 ——
    容器 OOM 就是这么来的, 而回填偏偏是"部署后每个项目必跑一次"的动作。

    ``limit=None`` 关掉上限, 扫全量。**只有核对用途该这么调**(见
    ``core.backfill_gap``): 一个"验收标准"如果只看了前 5000 条就报"回填完了",
    那它报的绿是假的 —— 而验收标准报假绿正是本仓最怕的那类失败。回填本身仍然
    带上限, 上限就是它的已知边界, 不该被核对路径顺手抹掉。(codex review · #63)
    """
    def _build(off, lim):
        return (sb.table("items")
                  .select(_LEGACY_ITEM_COLS)
                  .eq("batches.project_id", project_id)
                  .order("created_at", desc=True)
                  .order("id", desc=True)
                  .range(off, off + lim - 1))

    try:
        for raw in _paged_iter(_build, page=page, hard_cap=limit):
            yield [r for r in map(_legacy_row, raw) if r]
    except Exception:
        logger.exception("read legacy versions failed (project=%s)", project_id)
        raise


_LEGACY_ITEM_COLS = ("id, best_version_id, user_id, created_at, "
                     "versions(id, title, body, version_num, embedding), "
                     # params 带上: 行里标出补录副本(TV 审计 B-19), 回填照常收它们
                     # (副本也要指纹, 不然和它正文相同的 TV 笔记隔天又补一份), 只是
                     # 核对 / 清单的数字要把"真写"和"副本"分开说。
                     "batches!inner(project_id, params)")


def _legacy_row(item: dict) -> dict | None:
    """一个 item 的定稿版本(best; 没有 best 就取最新一版), 回填要的那一行。没版本、标题正文都空的回 None。"""
    versions = item.get("versions") or []
    if not versions:
        return None
    best = item.get("best_version_id")
    chosen = next((v for v in versions if v.get("id") == best), None)
    if chosen is None:
        chosen = max(versions, key=lambda v: v.get("version_num") or 0)
    title = (chosen.get("title") or "").strip()
    body = (chosen.get("body") or "").strip()
    if not (title or body):
        return None
    return {
        "version_id": chosen.get("id"),
        "user_id": item.get("user_id"),
        "title": title,
        "body": body,
        "embedding": db._parse_pgvector(chosen.get("embedding")),
        "ingest": is_ingest_batch(item.get("batches")),
    }


def legacy_version_rows_for(sb, project_id: str, version_ids) -> list[dict]:
    """点名的那几版, 形态同 ``legacy_version_pages`` 的一行; 只回本项目的、而且【现在】仍是自己 item 定稿版本的那些。

    tv-sync 的指纹自愈(core._heal_fingerprint_gaps)用: 它从 ``versions_for_linking`` 扫的是整个项目, 原来补的时候却走
    ``legacy_version_pages`` 的默认 5000 上限再按 id 筛 —— 更老的那一版缺指纹, 每晚报 missing 1 / rebuilt 0、不报错
    (codex review on #146)。这里按 id 直接取: 先查这几版的 item, 再按 item 取(和翻页那条同一个 select、同一个"定稿版本"
    口径), 所以 best 已经挪走的那版不会回来。
    """
    wanted = {str(v) for v in version_ids}
    if not wanted:
        return []
    item_ids: list[str] = []
    for chunk in db._in_chunks(sorted(wanted), 100):
        res = sb.table("versions").select("id, item_id").in_("id", chunk).execute()
        item_ids += [str(r["item_id"]) for r in (res.data or []) if r.get("item_id")]
    out: list[dict] = []
    for chunk in db._in_chunks(list(dict.fromkeys(item_ids)), 100):
        res = (sb.table("items").select(_LEGACY_ITEM_COLS)
               .in_("id", chunk).eq("batches.project_id", project_id).execute())
        out += [r for r in map(_legacy_row, res.data or []) if r and str(r["version_id"]) in wanted]
    return out


def existing_fingerprint_version_ids(sb, project_id: str) -> set[str]:
    """已经有指纹的 version_id —— 回填要幂等, 重跑不能造重复行。

    ⚠️ 必须翻页(审计 COR-005)。这是**幂等性本身所依赖的那个集合**: 原来是一次
    裸 select 无 limit 无翻页, 被 PostgREST 的 ``db-max-rows``(默认 1000)静默
    截断之后, 超出的 version_id 看起来"还没有指纹" —— 重跑 backfill 会给它们
    **再插一遍**。而重复指纹会抬高后续 Jaccard / 余弦, 把正常选题误判成撞车。
    幂等的读一旦不全, 幂等就是假的, 且没有任何报错。
    ``id`` 做排序键保证翻页确定(主键唯一稳定)。
    """
    try:
        rows = _paged(lambda off, lim: (
            sb.table("draft_fingerprints").select("version_id")
              .eq("project_id", project_id)
              .not_.is_("version_id", "null")
              .order("id")
              .range(off, off + lim - 1)
        ))
        return {r["version_id"] for r in rows if r.get("version_id")}
    except Exception:
        logger.exception("read existing fingerprint version_ids failed")
        raise


def fingerprint_row_count(sb, project_id: str) -> int:
    """这个项目在指纹表里**一共**多少行 —— 含 version_id 为空的那些。

    ⚠️ 与 ``existing_fingerprint_version_ids`` 不是一回事, 别拿后者的 len 冒充
    它: 那个函数 ``.not_.is_("version_id","null")`` 过滤掉了空 version 的行、
    而且返回的是 **set**(去重)。也就是说它数不到写作台经 commit_drafts 写进来
    的那批 —— 那批恰恰**就是** version_id 为空的。(codex review · #63: 我原来
    正是拿 len(那个 set) 当"总行数"报出去, 说明文字还专门写着"含 commit_drafts
    写进来的", 正好说反。)
    """
    res = (sb.table("draft_fingerprints").select("id", count="exact")
             .eq("project_id", project_id).limit(1).execute())
    return int(res.count or 0)


# ``set_fingerprint_vector`` 的 ``expect`` 哨兵: "这一行本来就该没有向量"。
# 用独立哨兵而不是 None —— None 是个**真实取值**(有向量但不知道哪个模型产的)。
VECTOR_ABSENT = object()


def fingerprints_needing_vectors(sb, project_id: str | None, model: str,
                                 limit: int = 2000) -> list[dict]:
    """指纹库里【标题向量不可用】的行。给 reembed 用。

    ``project_id`` 为 None(2026-10-30 复审): 不分项目, 给 tv-sync 每晚顺手补向量用(core.reembed_after_sync, 带上限)。
    每行带 ``project_id``, 调用方据此报涉及几个项目。

    "不可用" 有三种, 三种都要修:

      1. ``title_embedding IS NULL``            —— 从来没算过(原来只有这一种);
      2. 有向量但 ``embedding_model IS NULL``   —— 来路不明(老行, 或 backfill
         复用了 ``versions.embedding`` 这种没有模型标记的历史向量);
      3. 有向量但 ``embedding_model`` 不是当前模型 —— 换过模型了。

    ⚠️ **后两种是 2026-08-26 换模型时补的(codex review · #65 P1)。** 原来只扫
    第 1 种, 于是换模型之后老行既进不了比对(模型不符被排除)、又永远不会被
    重算 —— 卡在一个**没有出口**的状态里, 而且不报错。修一半比不修更坏。

    为什么不能靠 backfill 补: backfill 扫的是 items × versions, 而 WorkBuddy
    写的稿子 version_id 是空的、根本不在 autowriter.versions 里。欠费那几天
    commit 进来的行, backfill 永远看不到 —— 只能从指纹表这一侧修。

    ⚠️ 拆成三次查询而不是一句 ``.or_()``: PostgREST 的 or 语法(``a.is.null,
    b.neq.x``)在假件里是 no-op, 写成 or 就等于这三条过滤【没有任何测试守着】,
    而这里恰恰是"漏一种就卡死"的地方。三次平凡过滤换来三条都能被断言,
    值这个来回 —— reembed 是运维命令, 不是热路径。

    ⚠️ 同 legacy_versions: 裸 ``.limit(2000)`` 会被服务端钳到 db-max-rows,
    reembed 一次只修最近的那批却报"补完了"(审计 COR-006)。翻页取全, ``id``
    做次级键。整批读完之后才开始写(set_fingerprint_vector), 所以翻页期间
    过滤条件不会被自己改动影响。
    """
    def _base():
        q = sb.table("draft_fingerprints").select("id, project_id, title, embedding_model")
        return (q.eq("project_id", project_id) if project_id is not None else q).neq("title", "")

    def _page(extra):
        return _paged(
            lambda off, lim: extra(_base())
                .order("created_at", desc=True)
                .order("id", desc=True)
                .range(off, off + lim - 1),
            hard_cap=limit,
        )

    rows: list[dict] = []
    seen: set[str] = set()
    for tag, extra in (
        # 1 · 压根没算过
        (VECTOR_ABSENT, lambda q: q.is_("title_embedding", "null")),
        # 2 · 有向量, 但来路不明
        (None, lambda q: q.not_.is_("title_embedding", "null")
                          .is_("embedding_model", "null")),
        # 3 · 有向量, 但是别的模型产的
        ("other", lambda q: q.not_.is_("title_embedding", "null")
                             .not_.is_("embedding_model", "null")
                             .neq("embedding_model", model)),
    ):
        for r in _page(extra):
            rid = str(r.get("id"))
            if rid in seen:
                continue
            seen.add(rid)
            # 回写时要做 CAS, 得知道"我以为它现在是什么"。第 3 类用行里读到的
            # 真实模型名, 不用占位的 "other"。
            r["_expect"] = (r.get("embedding_model") if tag == "other" else tag)
            rows.append(r)
            if len(rows) >= limit:
                return rows
    return rows


def set_fingerprint_vector(sb, row_id: str, vec: list[float], model: str,
                           *, expect=VECTOR_ABSENT) -> bool:
    """给一条指纹写标题向量 + 记下是哪个模型产的。**带 CAS**。

    ``expect`` 说的是"我读到这一行的时候它是什么状态", 三种:

      · ``VECTOR_ABSENT``(默认) —— 当时没有向量。只在仍然没有时才写。
      · ``None``               —— 当时有向量但没有模型标记(来路不明)。
      · ``"<模型名>"``          —— 当时是这个模型产的向量。

    为什么要 CAS 而不是无条件覆盖: reembed 是**先整批读、再逐行写**的(见
    fingerprints_needing_vectors 的说明), 读和写之间可能有别的进程把同一行
    刷成了当前模型。无条件覆盖会用一个更旧的批次盖掉更新的结果, 而且不报错。

    原来的写法是硬编码 ``.is_("title_embedding","null")`` —— 那既是 CAS 也是
    "只补空行"的过滤器。换模型之后这两件事必须分开: 过滤在
    fingerprints_needing_vectors, CAS 在这里。(codex review · #65 P1)
    """
    q = (sb.table("draft_fingerprints")
           .update({"title_embedding": vec, "embedding_model": model})
           .eq("id", row_id))
    if expect is VECTOR_ABSENT:
        q = q.is_("title_embedding", "null")
    elif expect is None:
        q = q.not_.is_("title_embedding", "null").is_("embedding_model", "null")
    else:
        q = q.eq("embedding_model", expect)
    return bool(q.execute().data)


def fingerprint_pages(sb, project_id: str, page: int = PAGE):
    """项目的全部指纹行, 逐页 yield。给"换了规范化口径之后重算"用。

    只取重算需要的列: ``opening`` 能重算 opening_hash, ``version_id`` 决定
    ngram_hashes 能不能重算(正文只在 autowriter.versions 里, 指纹表**不存正文**)。

    逐页而不是一次拉全 —— 同 legacy_version_pages 的理由(审计 ROB-011)。
    ``id`` 做次级排序键, 否则 created_at 大量并列时翻页会漏行。
    """
    return _paged_iter(
        lambda off, lim: (
            sb.table("draft_fingerprints")
              .select("id, version_id, opening, opening_hash")
              .eq("project_id", project_id)
              .order("created_at").order("id")
              .range(off, off + lim - 1)
        ),
        page=page,
    )


def version_bodies(sb, version_ids: list[str]) -> dict[str, str]:
    """按 version_id 取正文。分块 + 翻页, 理由同 rule_counts_bulk。"""
    out: dict[str, str] = {}
    for chunk in db._in_chunks(list(version_ids)):
        for row in _paged(lambda off, lim, _c=chunk: (
                sb.table("versions").select("id, body")
                  .in_("id", _c)
                  .order("id")
                  .range(off, off + lim - 1))):
            out[str(row["id"])] = row.get("body") or ""
    return out


def update_fingerprint_hashes(sb, row_id: str, *, opening_hash: str,
                              ngram_hashes: list[str] | None) -> bool:
    """重写一行的确定性指纹。``ngram_hashes=None`` 表示这行的正文找不回来,
    只更新 opening_hash, 四字串那一路保持原样(并由调用方报出去)。"""
    patch: dict = {"opening_hash": opening_hash}
    if ngram_hashes is not None:
        patch["ngram_hashes"] = ngram_hashes
    res = (sb.table("draft_fingerprints").update(patch)
             .eq("id", row_id).execute())
    return bool(res.data)


def existing_fingerprint_sketches(sb, project_id: str,
                                  opening_hashes: list[str]) -> dict[str, set[tuple]]:
    """这些开头哈希在本项目指纹库里已有的行, 连同各自的四字串 sketch。给 ingest 做幂等。

    返回 {opening_hash: {tuple(sorted(ngram_hashes)), ...}}。调用方要拿**开头 +
    整篇 sketch** 一起比才算同一篇: 开头哈希只是正文前 25 个字, 小红书同一个模板
    开头("家人们谁懂啊…")能起一百篇不同的稿子, 只按它去重会把后面九十九篇全部
    跳过、指纹永远进不了库(codex review)。sketch 是确定性的 bottom-k, 正文相同
    则相同; 正文不同而 sketch 完全相同的概率可以忽略。

    分块 .in_(): PostgREST 把 in 列表拼进 URL, 太长会被网关截掉而不报错。
    """
    found: dict[str, set[tuple]] = {}
    uniq = sorted({h for h in opening_hashes if h})
    for i in range(0, len(uniq), 200):
        chunk = uniq[i:i + 200]
        rows = (sb.table("draft_fingerprints").select("opening_hash, ngram_hashes")
                  .eq("project_id", project_id)
                  .in_("opening_hash", chunk).execute()).data or []
        for r in rows:
            oh = r.get("opening_hash")
            if oh:
                found.setdefault(oh, set()).add(tuple(sorted(r.get("ngram_hashes") or [])))
    return found


def write_fingerprints(sb, rows: list[dict]) -> int:
    """直插指纹(不查重)。只给【回填】用 —— 回填的是已发生的历史, 本来就该原样入库。

    定稿入库【不要】走这里, 走 commit_fingerprints_atomic。
    """
    if not rows:
        return 0
    sb.table("draft_fingerprints").insert(rows).execute()
    return len(rows)


# ── 定稿的身份 (batch / item / version) ───────────────────────────────────

# 写作台产出的 version 在 ``versions.ai_engine`` 里的取值。
#
# 为什么不写具体模型名: 稿子是**调用方**(WorkBuddy / Claude Code / 任何接了
# 这个 MCP 的客户端)写的, deskcore 只收成品 —— 服务端并不知道对面是哪个模型,
# 而且客户端报上来的也不可信。写一个诚实的"来自写作台"比编一个模型名好。
#
# TV 的 ``v_model_comparison`` 按 ``ai_engine`` GROUP BY 出胜率, 所以这个值会
# 自成一档: 「UI 批量生成(claude / gemini)」vs「写作台手写」。那正是想看的对比。
# 那个 view 已经在排除 ``'truth_vault_sync'``(TV 回写的占位版本), 同一个模式。
DESKCORE_AI_ENGINE = "deskcore"

# 写作台定稿落库时给 items 的状态。
#
# ⚠️ **必须是 pending, 不能是 approved** —— 这不是保守, 是避开一个已经修过一次
#    的 bug 的新入口。truth-vault 的 ``sync_autowriter_decisions_to_prepublish.py``
#    按 ``status in ('approved', 'needs_revision')`` 捞行, 把捞到的**全部**写进
#    ``prepublish_evaluations`` 且 ``evaluator_type='human'`` —— 它现在**不读**
#    我们刚加的 ``decision_source``(跨库审计 COR-004 的那三列 TV 侧还没接)。
#
#    也就是说: 这里只要写 'approved', 每一条写作台定稿都会立刻变成一条"人工评价"
#    去校准 TV 的评估模型。而写作台从来没有"打回"这个动作, 灌进去的会是**清一色
#    正例**。COR-004 治的正是"机器判定被当人工反馈", 这里换个门重犯一次。
#
#    pending + decision_source 留 NULL = 「这条稿子存在, 但没有任何审核决策」——
#    这是实话, 而且 TV 的 ``.in_(...)`` 过滤天然把它排除在外。
#
#    代价: 这些 item 会出现在审核页的待审列表里。导出中心也只导 approved, 所以
#    写作台的稿子走自己的导出(tools.export_drafts), 不蹭那条路。
DESKCORE_ITEM_STATUS = "pending"


def exc_label(exc: BaseException) -> str:
    """异常的类型名 + PostgREST / 驱动给的错误码(有才带)。不碰异常消息(外部评审 X1a, 同 app._exc_label 的口径; 这里类型名
    不带模块, 和原来回包里「类型: 消息」的前半截一样)。写路径 insert 的是带标题和正文的行, 违反约束时 PostgREST 的报错原文就是
    "Failing row contains (…整行…)": 要回给调用方或写进日志的, 只用这个。"""
    label = type(exc).__name__
    code = getattr(exc, "code", None)
    if isinstance(code, (str, int)) and not isinstance(code, bool) and str(code).strip():
        label += f" code={str(code)[:16]}"
    return label


def exc_frames(exc: BaseException, limit: int = 15) -> str:
    """异常的堆栈帧(文件 / 行号 / 函数 / 源码行), 不带最后那行「类型: 消息」(同 app._log_tool_failure)。"""
    return "".join(traceback.format_tb(exc.__traceback__, limit=-limit)).rstrip()


def mint_draft_identity(sb, project_id: str, user_id: str, tactic: str,
                        entries: list[dict], *,
                        batch_params: dict | None = None) -> dict:
    """给写作台的定稿建 batch → items → versions, 让它们在库里**有身份**。

    ── 为什么非有不可 ──────────────────────────────────────────────────
    在此之前, ``commit_drafts`` 只写 ``draft_fingerprints``, ``version_id``
    留空。core.py 里那段注释自己写着"WorkBuddy 写的稿子 version_id 为空、根本
    不在 autowriter.versions 里"。后果有三层, 一层比一层远:

      · 回填(``backfill_fingerprints`` 走 items × versions)永远看不到它们;
      · 角度台账的 ``consumed_version_id`` 只能塞一个 hash 出来的假 UUID;
      · **导出的 lineage 没有 version_id 可写** —— 而 TV 的
        ``v_model_comparison`` 正是 JOIN 在 ``autowriter.versions.id`` 上。
        于是"写作台写的稿子发出去爆没爆"这件事, 在数据上根本问不出来。

    ── id 是调用方先造好的 ────────────────────────────────────────────
    ``entries`` 里的 ``version_id`` 必须是**已经确定**的 UUID: 指纹行在这之前
    就已经带着它写进库了(见 core.commit_drafts 的顺序说明)。这里做的是把那个
    id 兑现成真实的 versions 行, 不是分配 id。

    每次调用建**一个** batch —— 一次 commit 就是一次交付, 这是最自然的分组,
    也让"这批是写作台写的"在 UI 里一眼可见。

    ── 半途失败要**报出已经建成的那部分** ──────────────────────────────
    返回 ``{"batch_id", "versions", "error"}``; ``error`` 非空 = 没建完。

    这里刻意不上抛。上抛的话调用方只能把整次 mint 当作没发生 —— 而 5 条里前 2 条
    的 items/versions **已经在库里了**, 连 batch_id 一起丢掉之后, 那两条谁也找不
    回来: 它们的指纹指向真实存在的 version, 却没有任何人知道该去导出它们。
    行在库里而调用方以为没有, 是比"报了个建不成的 id"更难查的一种不一致。

    ⚠️ 但**绝不**把没建成的 id 混进 ``versions`` —— 那个字典是"真的有这一行"的
    唯一凭据, 调用方拿它去导出。宁可少报, 不可多报。
    """
    if not entries:
        return {"batch_id": None, "versions": {}, "error": None}

    minted: dict[str, str] = {}
    batch_id = None
    # 这批是从哪个客户端来的(2026-11-17, clientmark, docs/deskcore.md §3.37): 每个写作台的 batch 都在这里带上, 调用方自己给了
    # 就用调用方的(底稿转正给的是 unknown)。只多一个 JSONB 键, 只有 app / basis 两个词(洗过的证据只进 batch_metrics.meta);
    # source / file / ai_engines 的意思都不变。for_batch 绝不抛。
    params = dict(batch_params or {"source": "deskcore"})
    params.setdefault(clientmark.KEY, clientmark.for_batch())
    try:
        batch = db.create_batch(
            sb, user_id=user_id, project_id=project_id, tactic=tactic or "",
            # 出处记在 batch 上。**不碰 items.external_source** —— 那列的语义是
            # "从 TV 同步进来的 item"(migrations/000 §items, 值恒为 'truth_vault',
            # 还挂着 items_external_source_per_user_uniq), TV 那边按它认自己的行。
            # 补进来的稿子(core.ingest_published)用 {"source": "ingest", "file": …}。
            params=params,
            ai_engines=[DESKCORE_AI_ENGINE])
        batch_id = batch["id"]
        _mint_entries(sb, batch_id, user_id, entries, minted, project_id=project_id)
    except Exception as exc:                    # noqa: BLE001
        # 日志和回包都只带类型 + 错误码(X1a, 见 exc_label): error 原样进 ingest_published / commit_drafts 的回包和日志,
        # 原文里可能是整行稿子。堆栈只记帧。
        label = exc_label(exc)
        logger.warning("mint draft identity failed: %s (project=%s, batch=%s, 已建成 %d/%d); 堆栈(不含异常消息):\n%s",
                       label, project_id, batch_id, len(minted), len(entries), exc_frames(exc))
        return {"batch_id": batch_id, "versions": minted, "error": label}
    return {"batch_id": batch_id, "versions": minted, "error": None}


MINT_BATCH_CHUNK = 100


def _mint_entry_single(sb, batch_id: str, user_id: str, e: dict,
                       minted: dict[str, str], *,
                       project_id: str | None = None) -> None:
    """单条建 item + version(回退路径与单篇路径共用); 超时重试撞上同 version_id 主键冲突时校验项目/写手/内容一致后幂等复用。"""
    vid = e["version_id"]
    if vid in minted:
        return
    when = {"created_at": e["created_at"]} if e.get("created_at") else {}
    item = (sb.table("items").insert({
        "batch_id": batch_id,
        "user_id": user_id,
        "status": DESKCORE_ITEM_STATUS,
        "best_version_id": vid,
        **when,
    }).execute().data or [{}])[0]
    item_id = item.get("id")
    if not item_id:
        raise RuntimeError(
            f"建 item 之后没拿到 id(batch={batch_id}) —— PostgREST 没回插入行, "
            "多半是 service client 的 returning 行为变了")

    try:
        sb.table("versions").insert({
            "id": vid,
            "item_id": item_id,
            "version_num": 1,
            "ai_engine": e.get("ai_engine") or DESKCORE_AI_ENGINE,
            "title": e.get("title") or "",
            "body": e.get("body") or "",
            "keywords": e.get("keywords") or [],
            **when,
        }).execute()
    except Exception as exc:
        try:
            db.delete_items(sb, [item_id])
        except Exception:
            logger.exception("orphan item %s cleanup failed", item_id)
        msg = str(exc).lower()
        if user_id and ("23505" in msg or "duplicate key" in msg):
            try:
                vrows = (sb.table("versions").select("id, item_id, title, body")
                           .eq("id", vid).limit(1).execute()).data or []
                vrow = vrows[0] if vrows and isinstance(vrows[0], dict) else None
                ex_item_id = vrow.get("item_id") if vrow else None
                same_text = (
                    vrow is not None
                    and (vrow.get("title") or "") == (e.get("title") or "")
                    and (vrow.get("body") or "") == (e.get("body") or "")
                )
                if ex_item_id and same_text:
                    irows = (sb.table("items").select("id, user_id, batch_id")
                               .eq("id", ex_item_id).limit(1).execute()).data or []
                    irow = irows[0] if irows and isinstance(irows[0], dict) else None
                    if irow and str(irow.get("user_id") or "") == str(user_id):
                        proj_ok = True
                        if project_id:
                            ex_bid = irow.get("batch_id")
                            brows = ((sb.table("batches").select("id, project_id")
                                        .eq("id", ex_bid).limit(1).execute()).data or []) if ex_bid else []
                            proj_ok = bool(
                                brows
                                and isinstance(brows[0], dict)
                                and str(brows[0].get("project_id") or "") == str(project_id)
                            )
                        if proj_ok:
                            minted[vid] = str(ex_item_id)
                            return
            except Exception:
                logger.debug("idempotent version lookup after 23505 failed for %s", vid, exc_info=True)
        raise

    minted[vid] = item_id


def _mint_entries(sb, batch_id: str, user_id: str, entries: list[dict],
                  minted: dict[str, str], *,
                  project_id: str | None = None) -> None:
    """按批建 items(直接携带 best_version_id) + versions; 中途失败先清理未挂接版本的临时 item,
    再仅对尚未建成的条目回退逐条创建, 绝不重放已成功条目。
    """
    first_exc: Exception | None = None
    for start in range(0, len(entries), MINT_BATCH_CHUNK):
        chunk = [e for e in entries[start:start + MINT_BATCH_CHUNK] if e["version_id"] not in minted]
        if not chunk:
            continue
        if len(chunk) == 1:
            try:
                _mint_entry_single(sb, batch_id, user_id, chunk[0], minted, project_id=project_id)
            except Exception as exc:
                if first_exc is None:
                    first_exc = exc
            continue

        any_created = any(e.get("created_at") for e in chunk)
        fallback_now = iso_now() if any_created else None
        item_payloads = []
        for e in chunk:
            when = {"created_at": e.get("created_at") or fallback_now} if any_created else {}
            item_payloads.append({
                "batch_id": batch_id,
                "user_id": user_id,
                "status": DESKCORE_ITEM_STATUS,
                "best_version_id": e["version_id"],
                **when,
            })

        created_item_ids: list[str] = []
        try:
            items_data = sb.table("items").insert(item_payloads).execute().data or []
            created_item_ids = [str(r["id"]) for r in items_data if isinstance(r, dict) and r.get("id")]
            if len(created_item_ids) != len(chunk):
                raise RuntimeError(
                    f"批量建 item 返回行数不符(期望 {len(chunk)}, 实际 {len(created_item_ids)}, batch={batch_id})")

            by_best = {
                str(r.get("best_version_id")): str(r["id"])
                for r in items_data
                if isinstance(r, dict) and r.get("best_version_id") and r.get("id")
            }
            if len(by_best) == len(chunk) and all(e["version_id"] in by_best for e in chunk):
                ordered_item_ids = [by_best[e["version_id"]] for e in chunk]
            else:
                ordered_item_ids = list(created_item_ids)

            version_payloads = []
            for k, e in enumerate(chunk):
                when = {"created_at": e.get("created_at") or fallback_now} if any_created else {}
                version_payloads.append({
                    "id": e["version_id"],
                    "item_id": ordered_item_ids[k],
                    "version_num": 1,
                    "ai_engine": e.get("ai_engine") or DESKCORE_AI_ENGINE,
                    "title": e.get("title") or "",
                    "body": e.get("body") or "",
                    "keywords": e.get("keywords") or [],
                    **when,
                })

            sb.table("versions").insert(version_payloads).execute()
            for k, e in enumerate(chunk):
                minted[e["version_id"]] = ordered_item_ids[k]
        except Exception as batch_exc:
            if created_item_ids:
                try:
                    db.delete_items(sb, created_item_ids)
                except Exception:
                    logger.exception("orphan batch items (%d) cleanup failed", len(created_item_ids))
            # 只记类型 + 错误码(X1a): 这里 insert 的 versions 行带标题和正文, 报错原文前 200 字就是稿子开头
            logger.warning("batch mint entries failed (batch=%s, n=%d), falling back per-item: %s",
                           batch_id, len(chunk), exc_label(batch_exc))
            for e in chunk:
                if e["version_id"] in minted:
                    continue
                try:
                    _mint_entry_single(sb, batch_id, user_id, e, minted, project_id=project_id)
                except Exception as item_exc:
                    if first_exc is None:
                        first_exc = item_exc

    if first_exc is not None:
        raise first_exc


# ── 改稿替换旧版(2026-09-18, 交付即入库的配套) ─────────────────────────
# 交付即入库之后, 用户让改某一条时新稿会撞上它自己旧版的指纹。替换的做法是:
# 先把旧 item 全部版本的指纹摘下来(留副本), 新稿走同一套闸, 入了库就在旧 item
# 上加一版; 没入库就把指纹原样放回。下面五个函数是那条路的库操作, 各自只做一件事。

def version_ids_of_items(sb, item_ids: list[str]) -> dict[str, list[dict]]:
    """``item_id`` → ``[{"id", "version_num"}, …]``。没版本的 item 也在, 值为空列表。"""
    out: dict[str, list[dict]] = {str(i): [] for i in item_ids}
    for chunk in db._in_chunks(list(dict.fromkeys(item_ids)), 100):
        res = (sb.table("versions").select("id, item_id, version_num")
               .in_("item_id", chunk).execute())
        for v in (res.data or []):
            out.setdefault(str(v["item_id"]), []).append(
                {"id": str(v["id"]), "version_num": int(v.get("version_num") or 0)})
    return out


def fingerprint_rows_for_versions(sb, project_id: str, version_ids: list[str]) -> list[dict]:
    """这些版本在指纹库里的**整行**(select *), 给"摘下来之后还能放回去"用。"""
    rows: list[dict] = []
    for chunk in db._in_chunks(list(dict.fromkeys(version_ids)), 100):
        res = (sb.table("draft_fingerprints").select("*")
               .eq("project_id", project_id).in_("version_id", chunk).execute())
        rows.extend(res.data or [])
    return rows


def fingerprinted_version_ids(sb, project_id: str, version_ids) -> set[str]:
    """``version_ids`` 里在本项目指纹库已经有行的那几版。只按 id 查, 不翻整个项目 —— tv-sync 的指纹自愈在项目写锁里
    用它(review on #146): 锁里原来整项目翻三遍 version_id, 大项目上一页一千行要翻上百次, 这期间存稿都在等这把锁。"""
    out: set[str] = set()
    for chunk in db._in_chunks(sorted({str(v) for v in version_ids}), 100):
        res = (sb.table("draft_fingerprints").select("version_id")
               .eq("project_id", project_id).in_("version_id", chunk).execute())
        out |= {str(r["version_id"]) for r in (res.data or []) if r.get("version_id")}
    return out


def delete_fingerprints_for_versions(sb, project_id: str, version_ids: list[str]) -> int:
    n = 0
    for chunk in db._in_chunks(list(dict.fromkeys(version_ids)), 100):
        res = (sb.table("draft_fingerprints").delete()
               .eq("project_id", project_id).in_("version_id", chunk).execute())
        n += len(res.data or [])
    return n


def restore_fingerprint_rows(sb, rows: list[dict]) -> int:
    """把 ``fingerprint_rows_for_versions`` 拿到的行原样插回去(id 一并保留)。"""
    if not rows:
        return 0
    sb.table("draft_fingerprints").insert(rows).execute()
    return len(rows)


def add_version_to_item(sb, item_id: str, *, version_id: str, version_num: int,
                        title: str, body: str, keywords: list | None = None,
                        ai_engine: str = DESKCORE_AI_ENGINE) -> None:
    """给已有的 item 加一版。``version_num`` 由调用方按 max+1 算(UNIQUE(item_id, version_num))。"""
    sb.table("versions").insert({
        "id": version_id, "item_id": item_id, "version_num": int(version_num),
        "ai_engine": ai_engine, "title": title or "", "body": body or "",
        "keywords": keywords or [],
    }).execute()


def _as_params(params) -> dict:
    """``batches.params`` 是 jsonb, PostgREST 回 dict; 老行 / 假件可能给字符串。认不出 → {}。"""
    if isinstance(params, str):
        import json
        try:
            params = json.loads(params)
        except ValueError:
            return {}
    return params if isinstance(params, dict) else {}


def batch_params_for_items(sb, item_ids: list[str]) -> dict[str, dict]:
    """这些 item 所在 batch 的 ``params`` (``batch_id`` → dict)。"""
    return batch_params(sb, list(batch_ids_of_items(sb, item_ids).values()))


def batch_ids_of_items(sb, item_ids: list[str]) -> dict[str, str]:
    """``item_id`` → ``batch_id``。查不到的、没有 batch 的不在里面。"""
    out: dict[str, str] = {}
    for chunk in db._in_chunks(list(dict.fromkeys(item_ids)), 100):
        res = sb.table("items").select("id, batch_id").in_("id", chunk).execute()
        for r in res.data or []:
            if r.get("batch_id"):
                out[str(r["id"])] = str(r["batch_id"])
    return out


def batch_params(sb, batch_ids: list[str]) -> dict[str, dict]:
    """``batch_id`` → ``params``(dict; 认不出的当 {})。"""
    out: dict[str, dict] = {}
    for chunk in db._in_chunks(list(dict.fromkeys(batch_ids)), 100):
        res = sb.table("batches").select("id, params").in_("id", chunk).execute()
        for r in res.data or []:
            out[str(r["id"])] = _as_params(r.get("params"))
    return out


def batch_projects(sb, batch_ids: list[str]) -> dict[str, str]:
    """``batch_id`` → 它所在的 ``project_id``(排好版的页面用, 2026-11-12: 令牌里只有 batch id, 先查出是哪个项目, 再走
    ``batch_drafts`` 那条只认本项目的路)。查不到的不在里面。出错上抛。"""
    out: dict[str, str] = {}
    for chunk in db._in_chunks(list(dict.fromkeys(batch_ids)), 100):
        res = sb.table("batches").select("id, project_id").in_("id", chunk).execute()
        for r in res.data or []:
            if r.get("project_id"):
                out[str(r["id"])] = str(r["project_id"])
    return out


def batch_drafts(sb, project_id: str, batch_ids: list[str]) -> dict[str, dict]:
    """改稿重存时把原来那一整批交付稿拼回来用(2026-10-30, core._whole_batch_delivery): 这几个 batch(只认本项目的,
    别的项目的查不出来)的 ``params`` / ``created_at``, 和每个 item 的全部版本 id 与它现在的那一版(代表版本, 同
    ``_representative_version``: best_version_id 指的那一版, 没指就最新那一版)的标题正文。

    回 ``{batch_id: {"params", "created_at", "items": [{"item_id", "created_at", "version_ids": [...],
    "current": {"id", "title", "body"} | None}]}}``。``version_ids`` 按版本号从旧到新排(2026-11-12: 原来是按 version 的 id,
    而 id 是随机的 UUID —— 排好版的页面要找「最近记过话题 / 评论的那一版」, 按 id 倒着找到的是随便哪一版); item 的
    ``created_at`` 给页面排没记顺序的 batch 用(一批里的 item 是照写手传的顺序一篇一篇建的)。三次查询(batches / items /
    versions), 都按 id 分块、翻页拉全。出错上抛: 调用方退回只拼这次的几篇, 说清原因, 不会拼出半批。"""
    out: dict[str, dict] = {}
    for chunk in db._in_chunks(list(dict.fromkeys(batch_ids)), 100):
        res = (sb.table("batches").select("id, params, created_at")
                 .in_("id", chunk).eq("project_id", project_id).execute())
        for r in res.data or []:
            out[str(r["id"])] = {"params": _as_params(r.get("params")), "created_at": r.get("created_at"),
                                 "items": []}
    if not out:
        return out
    items: list[dict] = []
    for chunk in db._in_chunks(list(out), 100):
        items += _paged(lambda off, lim, _c=chunk: (
            sb.table("items").select("id, batch_id, best_version_id, created_at")
              .in_("batch_id", _c).order("id").range(off, off + lim - 1)))
    versions: dict[str, list[dict]] = {}
    for chunk in db._in_chunks([str(it["id"]) for it in items], 100):
        for v in _paged(lambda off, lim, _c=chunk: (
                sb.table("versions").select("id, item_id, title, body, version_num")
                  .in_("item_id", _c).order("id").range(off, off + lim - 1))):
            versions.setdefault(str(v["item_id"]), []).append(v)
    for it in items:
        vs = sorted(versions.get(str(it["id"])) or [], key=lambda v: v.get("version_num") or 0)
        cur = _representative_version({"versions": vs, "best_version_id": it.get("best_version_id")})
        out[str(it["batch_id"])]["items"].append({
            "item_id": str(it["id"]), "created_at": it.get("created_at"), "version_ids": [str(v["id"]) for v in vs],
            "current": ({"id": str(cur["id"]), "title": cur.get("title") or "", "body": cur.get("body") or ""}
                        if cur else None)})
    return out


def desk_batches_since(sb, project_id: str, since: str, *, limit: int = 40) -> list[dict]:
    """这个项目里写作台自己存的 batch(``params.source = deskcore``; 补录的、界面生成的不算)里 ``since`` 之后建的, 新的在前,
    至多 ``limit`` 个: ``[{"id", "created_at"}]``。一次查询, 只取这两列(``batches_project_idx`` 管着 project_id)。
    排好版的页面认「同一次交付分几组存」用(core._view_session_batches, 2026-11-12)。出错上抛。"""
    res = (sb.table("batches").select("id, created_at").eq("project_id", project_id)
             .eq("params->>source", "deskcore").gte("created_at", since)
             .order("created_at", desc=True).limit(limit).execute())
    return [{"id": str(r["id"]), "created_at": r.get("created_at")} for r in res.data or [] if r.get("id")]


def merge_batch_params(sb, batch_id: str, patch: dict) -> None:
    """把 ``patch`` 并进 ``batches.params`` (读-并-写; 调用方持项目写锁, 同一 batch 不会并发改)。"""
    res = sb.table("batches").select("params").eq("id", batch_id).limit(1).execute()
    cur = _as_params((res.data or [{}])[0].get("params"))
    sb.table("batches").update({"params": {**cur, **patch}}).eq("id", batch_id).execute()


def point_item_at_version(sb, item_id: str, version_id: str, *, reset_decision: bool) -> None:
    """把 item 的 best_version_id 指到新版。

    ``reset_decision``: 旧版已经被人审过(approved / needs_revision)的, 新版是另一
    篇稿子, 那个结论不再成立 —— 重置回 pending, 出处记 SYSTEM(既非审稿也非检测,
    见 db.DecisionSource)。没审过的**不碰决策三列**: 入库路径不许盖决策戳。
    """
    if reset_decision:
        db.update_item_status(sb, item_id, "pending", best_version_id=version_id,
                              source=db.DecisionSource.SYSTEM)
    else:
        sb.table("items").update({"best_version_id": version_id}).eq("id", item_id).execute()


def items_for_versions(sb, project_id: str,
                       version_ids: list[str]) -> dict[str, dict]:
    """``version_id`` → ``{"item_id", "status", "decision_source"}``，**只认本项目的**。

    归属由数据库钉死，走的是和 ``_export_rows_by_version`` 同一条路:
    ``items!inner`` 一路 inner 到 ``batches``，再 ``.eq`` 上 project_id。
    别的项目的 version_id **查不出来** —— 于是调用方拿不到它的 item_id，
    不需要在 Python 里再判一次归属（少一处判据就少一处能写错的地方）。

    同时回 ``status`` 与 ``decision_source``，好让审核入口能分清
    「这条还没人审」和「这条已经被谁审过了」——两者都该让调用方看见，
    而不是闷头覆盖。

    还顺路带回 ``version_created_at``(被审这一版建出来的时刻, 同一行上的列, 不多一次
    查询): ``review_drafts`` 拿它算 ``decided_within_s``(审计 A-01)。**按版本不按批次**
    (codex review on #94, P2): 替换稿是往原 item 加新版本, batch_id 不变, 按批次算会把
    "入库 10 秒就自审"量成几天。``batch_created_at`` 仍带回, 只作参考。缺哪个就 None。
    """
    out: dict[str, dict] = {}
    for chunk in db._in_chunks(list(dict.fromkeys(version_ids)), 100):
        res = (sb.table("versions")
                 .select("id, created_at, items!inner(id, user_id, created_at, status, decision_source, "
                         "batch_id, batches!inner(project_id, created_at))")
                 .in_("id", chunk)
                 .eq("items.batches.project_id", project_id)
                 .execute())
        for v in (res.data or []):
            item = v.get("items") or {}
            if not item.get("id"):
                continue
            out[str(v["id"])] = {
                "item_id": str(item["id"]),
                "user_id": str(item["user_id"]) if item.get("user_id") else None,
                "item_created_at": item.get("created_at"),
                "status": item.get("status"),
                "decision_source": item.get("decision_source"),
                "version_created_at": v.get("created_at"),
                "batch_created_at": (item.get("batches") or {}).get("created_at"),
            }
    return out


def drafts_for_export(sb, project_id: str, *, batch_id: str | None = None,
                      version_ids: list[str] | None = None,
                      limit: int = 200) -> list[dict]:
    """取要导出的稿子, 产出 ``exporter`` 认的行形状(带四个 lineage id)。

    ── 为什么不复用导出中心那条路 ──────────────────────────────────────
    ``app._collect_approved_items`` 第一行就是 ``if item["status"] != "approved"``。
    而写作台的稿子是 ``pending`` 且**永远不会**变成 approved —— 它们从没进过审核
    流(理由见 ``DESKCORE_ITEM_STATUS``)。拿那条路导等于永远导出空。

    所以这里按 **batch / version 直接点名**, 不看 status。语义也更对: 调用方要导的
    是"我刚提交的那一批", 不是"审核通过的那些"。

    ``batches!inner(project_id)`` 这个 inner join 顺带把归属钉死: 别的项目的
    batch_id 传进来会查不到行, 而不是导出别人的稿子。

    ⚠️ 出错**上抛**, 不返回空列表。空列表会被 core 报成 "没找到可导的稿子",
       于是一次数据库故障和"这批确实没有"长得一模一样 —— 调用方看到一个像是
       成功的 count: 0 就不会重试, 也不会报告故障。(codex review P2)
    """
    if version_ids:
        return _export_rows_by_version(sb, project_id, version_ids, limit)
    if batch_id:
        return _export_rows_by_batch(sb, project_id, batch_id, limit)
    return []


def _export_rows_by_version(sb, project_id: str, version_ids: list[str],
                            limit: int) -> list[dict]:
    """点名了 version 就**从 versions 表查**, 过滤下推到数据库。

    ⚠️ 原来这条路是"先取项目里最早的 200 个 item, 再在 Python 里挑 version"。
       项目一旦超过 200 个 item, **刚 commit 的那一批永远落在窗口外** —— 拿它
       返回的 version_id 原样去导出会得到"没找到可导的稿子", 而 id 明明是对的。
       ``order(created_at)`` 还是升序(最早的在前), 所以最新的那批是第一个被挤掉
       的。(codex review P1)

    ``items!inner(...)`` 一路 inner 到 batches, 归属仍然由数据库钉死。
    """
    rows: list[dict] = []
    for chunk in db._in_chunks(list(dict.fromkeys(version_ids)), 100):
        res = (sb.table("versions")
                 .select("id, title, body, keywords, ai_engine, version_num, "
                         "items!inner(id, batch_id, batches!inner(project_id))")
                 .in_("id", chunk)
                 .eq("items.batches.project_id", project_id)
                 .limit(limit)
                 .execute())
        for v in (res.data or []):
            item = v.get("items") or {}
            rows.append(_export_row(project_id, item, v))
        if len(rows) >= limit:
            break
    return rows[:limit]


def _export_rows_by_batch(sb, project_id: str, batch_id: str,
                          limit: int) -> list[dict]:
    """只给了 batch 就取每个 item 的**代表版本**(与导出中心同口径)。"""
    res = (sb.table("items")
             .select("id, batch_id, best_version_id, created_at, "
                     "versions(id, title, body, keywords, ai_engine, version_num), "
                     "batches!inner(project_id)")
             .eq("batches.project_id", project_id)
             .eq("batch_id", batch_id)
             .order("created_at", desc=False)
             .limit(limit)
             .execute())

    out: list[dict] = []
    for item in (res.data or []):
        chosen = _representative_version(item)
        if chosen is not None:
            out.append(_export_row(project_id, item, chosen))
    return out


def _representative_version(item: dict) -> dict | None:
    """一个 item 导出**哪一版** —— 与 ``app._collect_approved_items`` 同一口径。

    ⚠️ ``best_version_id`` 为空是**正常状态**, 不是异常: 每次「AI 迭代」都会
       显式清掉这个指针(app.py 的 R-036 —— 不清的话卡片和导出会一直停在迭代前
       的旧版本)。原来这里写的是 ``if best and v["id"] != best: continue``,
       于是 best 为空时**每一版都会被 append** —— 导出的表里同一篇稿子出现好几
       行, 新旧混在一起, 而每一行看上去都是合法的。用户照着它发, 发出去的可能
       是被迭代掉的那一版。(codex review P1)

    指针指向一个不在列表里的 version 时也回退到最新版 —— 与那边的
    ``next(..., versions[-1])`` 一致。
    """
    versions = sorted(item.get("versions") or [],
                      key=lambda v: v.get("version_num") or 0)
    if not versions:
        return None
    best = item.get("best_version_id")
    if best:
        return next((v for v in versions if v.get("id") == best), versions[-1])
    return versions[-1]


def _export_row(project_id: str, item: dict, v: dict) -> dict:
    """exporter 认的行形状。lineage 的 key 与 ``exporter.LINEAGE_COLUMNS`` 对应。"""
    return {
        "title": (v.get("title") or "").strip(),
        "body": (v.get("body") or "").strip(),
        "keywords": v.get("keywords") or [],
        "ai_engine": v.get("ai_engine") or "",
        "version_num": v.get("version_num") or 1,
        "project_id": project_id,
        "batch_id": item.get("batch_id"),
        "item_id": item.get("id"),
        "version_id": v.get("id"),
    }


def commit_fingerprints_atomic(sb, project_id: str, rows: list[dict],
                               user_id: str | None,
                               ngram_hard: float,
                               *,
                               contain_hard: float | None = None,
                               contain_min_sample: int | None = None,
                               ) -> list[dict] | None:
    """定稿入库 + 【同一事务内重新查一遍】, 走 deskcore_commit_fingerprints RPC。

    为什么不能直接 insert: check_drafts 和 commit_drafts 是两次独立调用。两个
    队友各自 check 时都看到同一份旧指纹集、双双 pass, 然后各自 commit —— 两篇
    撞车的稿子都进了库。发牌那边已经用 advisory lock 串行化了, 这边不能留着。

    返回每条的 {idx, status, collided_with, detail}; RPC 不存在(迁移没跑)时
    返回 None, 由调用方降级。

    ⚠️ **两个版本的签名都要试**(审计 COR-014)。migrations/005 把这个函数从 4 参
    改成了 6 参(多了包含度的两个阈值)。只跑过 001~004 的库上还是 4 参版本, 而
    PostgREST 对"参数对不上"的报错文本里带 ``does not exist`` —— 那正好被
    ``rpc_missing()`` 认成"迁移压根没跑", 于是**整条原子写入路径会静默退化成
    直插**, check/commit 之间的竞态窗口重新打开, 而日志只说"migrations/001
    还没跑?"(完全误导)。分两步升级的库上这一定会发生。

    所以顺序是: 先按 6 参调; 只有它报"找不到"时才回退到 4 参再试一次;
    两次都找不到才是真的没跑迁移。
    """
    if not rows:
        return []
    base = {
        "_project_id": project_id,
        "_rows": rows,
        "_user_id": user_id,
        "_ngram_hard": ngram_hard,
    }
    attempts = []
    if contain_hard is not None or contain_min_sample is not None:
        wide = dict(base)
        if contain_hard is not None:
            wide["_contain_hard"] = contain_hard
        if contain_min_sample is not None:
            wide["_contain_min_sample"] = contain_min_sample
        attempts.append(("005", wide))
    attempts.append(("001", base))

    for n, (tag, args) in enumerate(attempts):
        try:
            res = sb.rpc("deskcore_commit_fingerprints", args).execute()
        except Exception as exc:
            if not rpc_missing(exc):
                raise
            if n + 1 < len(attempts):
                logger.warning(
                    "deskcore_commit_fingerprints 没有 migrations/005 那版签名, "
                    "回退到 4 参旧版 —— 写入侧仍会关竞态窗口, 但**不做包含度重查**"
                    "(短稿照搬长稿在 commit 这一关拦不住)。跑 migrations/005 修好。")
                continue
            logger.error(
                "deskcore_commit_fingerprints RPC 不存在(两种签名都试过) —— "
                "migrations/001 还没跑? 本次降级为直插(并发 check/commit 可能撞车)。")
            return None
        else:
            if tag == "001" and len(attempts) > 1:
                _rpc_missing_telemetry_commit_narrow()
            return res.data or []
    return None


def _rpc_missing_telemetry_commit_narrow() -> None:
    """回退到 4 参旧版时埋一行点。静默降级最怕的就是没人知道它降级了。"""
    try:
        import telemetry
        telemetry.log_event("deskcore_rpc_signature_old",
                            rpc="deskcore_commit_fingerprints",
                            hint="跑 migrations/005_deskcore_containment.sql")
    except Exception:
        pass


# ── 个人调校笔记 / 精修 diff(私有层) ──────────────────────────────────────

class CalibrationReadError(ValueError):
    """读取失败不能冒充首次使用: 后续保存会整份替换旧笔记。

    是 ValueError 的子类: 工具层把它收成 InvalidInput, 这句话原样回到调用方模型手里(不然只剩一个异常类型和 ref)。
    """


class StyleEditsReadError(CalibrationReadError):
    """读待吸收的精修(style_edits)失败(D-235): 不能冒充「没有可蒸馏的材料」—— record_edit 刚存的那条会被说成没东西可学,
    也不提示稍后补。继承 CalibrationReadError: record_edit / my_style 已有的「精修已保存、稍后再学」那条路照接。"""


def get_user_calibration(sb, project_id: str, user_id: str, *, strict: bool = True) -> tuple[str, str | None]:
    """读调校笔记, 回 (笔记, 版本)。

    strict=True(蒸馏 / 写回那几条路): 读不到就抛 CalibrationReadError —— 读失败当成「还没有笔记」的话,
    后面那次保存会拿一份空历史把旧笔记整份替换掉。
    strict=False(写作简报): 只是拿来当参考, 不会写回去。读不到就记一条日志、当作没有调校笔记接着走,
    和 021 之前一样 —— 一次读超时不该让 open_project 整个失败。
    """
    try:
        r = (sb.table("user_calibration_notes").select("notes, updated_at")
               .eq("project_id", project_id).eq("user_id", user_id)
               .limit(1).execute())
    except Exception as exc:
        # 两条路都记原因(异常类型、PostgREST 的 code、栈): strict 那条路到了工具层只剩一句 InvalidInput,
        # 不在这里记的话, 持续性的故障(权限被收、表结构不对)在日志里就只有一串「稍后再试」, 没法查。
        logger.exception("read user calibration failed")
        if not strict:
            return "", None
        raise CalibrationReadError("这次没读到已有的调校笔记, 所以没有生成可写回的蒸馏任务; 稍后再调 my_style") from exc
    if r.data:
        if strict and not r.data[0].get("updated_at"):
            raise CalibrationReadError("已有的调校笔记缺少版本, 所以没有生成可写回的蒸馏任务; 请用户找负责人看一下")
        return (r.data[0].get("notes") or "").strip(), r.data[0].get("updated_at")
    return "", None


STYLE_CAS_RPC = "deskcore_save_style_cas"
_style_cas_missing_warned = False


def style_cas_missing(exc: Exception) -> bool:
    """021 的函数是不是还没建。只认「这个函数不存在」这一种: PostgREST 的 PGRST202、Postgres 的 42883。

    故意比 rpc_missing 窄(那边连 "does not exist" 都认): 函数在、但里面报了别的错(权限、参数、库故障), 必须原样
    上抛, 不能当成「没跑 021」然后退回覆盖写法。

    · 异常带 code 的(PostgREST 的 APIError): 只看 code, 不看正文 —— 正文里会印出项目 / 用户的 UUID、请求号,
      里面碰巧有 42883 这五个数字的话, 一个外键错、权限错就会被认成「没跑 021」。
    · 42883 还要求报错里点了这个函数的名字: 函数在、函数体里调的别的函数或运算符不存在, 也是 42883, 那不是没跑 021。
    · 不带 code 的: 才看正文, 也只认 pgrst202、带引号的 "42883"、或 PostgREST 那句 could not find the function。
    """
    msg = str(exc).lower()
    named = STYLE_CAS_RPC in msg
    code = str(getattr(exc, "code", "") or "").upper()
    if code:
        return code == "PGRST202" or (code == "42883" and named)
    if "pgrst202" in msg:
        return True
    return named and ("could not find the function" in msg or '"42883"' in msg or "'42883'" in msg)


def save_user_calibration(sb, project_id: str, user_id: str, notes: str) -> None:
    """021 之前的写法(整份 upsert, 不比较版本)。只在 021 的函数还没建时由 save_user_calibration_cas 退回来用。"""
    (sb.table("user_calibration_notes")
       .upsert({"project_id": project_id, "user_id": user_id, "notes": notes.strip()},
               on_conflict="project_id,user_id").execute())


def save_user_calibration_cas(sb, project_id: str, user_id: str, notes: str, *,
                              expected_revision: str, edit_ids: list[str],
                              team_id: str | None = None) -> dict | None:
    """021 / 027: 比较旧版本、替换完整笔记、销指定精修, 同一事务。冲突回 None。

    021/027 的函数还没建(负责人还没跑那份 SQL)时, 退回 021 之前的写法: 整份 upsert 笔记, 再按 id 销精修, 回包里
    ``revision`` 是 None、``fallback`` 是 True, 进程里只响一次警告。别的 RPC 错误照旧上抛, 不退回。
    """
    global _style_cas_missing_warned
    params = {
        "_project_id": project_id, "_user_id": user_id, "_notes": notes,
        "_expected_updated_at": None if expected_revision == "new" else expected_revision,
        "_edit_ids": edit_ids,
    }
    if team_id and str(team_id) != str(user_id):
        params["_team_id"] = team_id
    try:
        data = sb.rpc(STYLE_CAS_RPC, params).execute().data
    except Exception as exc:
        if not style_cas_missing(exc):
            raise
        if not _style_cas_missing_warned:
            _style_cas_missing_warned = True
            logger.warning("migrations/021_style_distillation_cas.sql / 027_writer_layers.sql 还没跑或版本落后: "
                           "调校笔记这次按 021 之前的写法保存(不比较版本), 跑过迁移之后自动改用新写法")
        save_user_calibration(sb, project_id, user_id, notes)
        return {"revision": None, "fallback": True,
                "edits_absorbed": mark_edits_distilled(sb, project_id, user_id, edit_ids)}
    if not isinstance(data, list):
        raise RuntimeError("调校笔记保存回执无法识别, 请调 my_style 核对当前笔记后再试")
    if not data:
        return None
    row = data[0]
    if (not isinstance(row, dict) or not row.get("revision")
            or not isinstance(row.get("edits_absorbed"), int) or isinstance(row["edits_absorbed"], bool)):
        raise RuntimeError("调校笔记保存回执无法识别, 请调 my_style 核对当前笔记后再试")
    return row


def clear_user_calibration_cas(sb, project_id: str, user_id: str, *, expected_revision: str) -> bool:
    """最后一条也撤掉了: 删这位写手在这个项目的那一行(库里的函数不收空笔记)。版本对不上回 False, 什么都没删。"""
    res = (sb.table("user_calibration_notes").delete()
           .eq("project_id", project_id).eq("user_id", user_id).eq("updated_at", expected_revision).execute())
    return bool(res.data)


def user_calibrations(sb, user_id: str) -> dict[str, tuple[str, str]]:
    """这位写手在每个项目的调校笔记: ``{project_id: (笔记, 版本)}``。读库出错原样上抛。"""
    rows = (sb.table("user_calibration_notes").select("project_id, notes, updated_at")
            .eq("user_id", user_id).execute()).data or []
    return {str(r["project_id"]): ((r.get("notes") or "").strip(), str(r.get("updated_at") or ""))
            for r in rows if r.get("project_id")}


def add_style_edit(sb, project_id: str, user_id: str, **fields) -> None:
    row = {"project_id": project_id, "user_id": user_id}
    row.update({k: v for k, v in fields.items() if v is not None})
    sb.table("style_edits").insert(row).execute()


def recent_style_edits(sb, project_id: str, user_id: str, limit: int = 8) -> list[dict]:
    """取最近的未吸收精修。**必须带 id** —— 销账要按这批的确切 id 来:
    save_user_calibration_cas 的事务只销这批 id, 不会吞掉快照外的精修(说明见 mark_edits_distilled)。

    读不到抛 StyleEditsReadError(D-235), 不回 []: 空列表只表示真的没有待吸收的精修。
    """
    try:
        res = (sb.table("style_edits")
                 .select("id, ai_title, ai_body, my_title, my_body, note")
                 .eq("project_id", project_id).eq("user_id", user_id)
                 .eq("distilled", False)
                 .order("created_at", desc=True).limit(limit).execute())
        return res.data or []
    except Exception as exc:
        logger.exception("read style_edits failed")
        raise StyleEditsReadError("这次没读到待吸收的精修, 所以没有生成蒸馏任务; 稍后再调 my_style") from exc


def mark_edits_distilled(sb, project_id: str, user_id: str,
                         edit_ids: list[str]) -> int:
    """把【指定的这几条】精修标记为已吸收。返回真的改到了几行。021 之前的写法, 只在 021 的函数还没建时用。

    ⚠️ edit_ids 是必需的, 不能退回"把这个人所有未吸收的都标掉"。
    蒸馏任务是一份【快照】(默认只取最近 8 条), 而笔记只覆盖了快照里那几条。
    按 user+project 全量销账会吃掉两类不在快照里的行:
      · 待吸收超过 8 条时, 第 9 条往后的从没进过任何一份笔记
      · 从"拿到任务"到"写回笔记"之间新 record_edit 进来的那些
    它们会从 pending_distillation 里消失, 却从来没影响过笔记 —— 用户喂了稿子,
    计数归零看着正常, 而那几条精修等于白喂。(codex review #56 P1)
    """
    if not edit_ids:
        return 0
    try:
        res = (sb.table("style_edits").update({"distilled": True})
                 .eq("project_id", project_id).eq("user_id", user_id)
                 .in_("id", list(edit_ids))
                 .eq("distilled", False).execute())
        return len(res.data or [])
    except Exception:
        logger.exception("mark style_edits distilled failed (notes are saved)")
        return 0


def count_pending_distillation(sb, project_id: str, user_id: str) -> int:
    """还没被吸收进调校笔记的精修条数。

    蒸馏搬到调用方模型之后, record_edit(存 diff, 交任务) 和 save_my_style(写回)
    是两步。中间断掉的话 diff 还在、笔记没变 —— "喂了稿子却没变得更像我", 而且
    没有任何报错。my_style 把这个数报出来, 断点才看得见。
    """
    try:
        return (sb.table("style_edits").select("id", count="exact")
                  .eq("project_id", project_id).eq("user_id", user_id)
                  .eq("distilled", False)
                  .limit(1).execute()).count or 0
    except Exception:
        logger.exception("count pending distillation failed")
        return 0


def count_style_edits(sb, project_id: str, user_id: str) -> int:
    try:
        return (sb.table("style_edits").select("id", count="exact")
                  .eq("project_id", project_id).eq("user_id", user_id)
                  .limit(1).execute()).count or 0
    except Exception:
        logger.exception("count style_edits failed")
        return 0


# ══════════════════════════════════════════════════════════════════════
# 写作台 ↔ TV 的稿子对照 (migrations/009_tv_links.sql)
# ══════════════════════════════════════════════════════════════════════

TV_NOTES_PAGE = 500


def tv_project_map(sb) -> list[dict]:
    """全部对照行: TV 的 project_id ↔ 写作台项目, 谁是补录目标。"""
    return list((sb.table("tv_project_map")
                 .select("tv_project_id, project_id, ingest_target, note")
                 .order("tv_project_id").execute()).data or [])


def projects_by_ids(sb, project_ids: list[str]) -> list[dict]:
    """按项目 id 批量只读取项目行(只取清点用的四列, CLI 清点用)。"""
    ids = sorted({str(pid) for pid in (project_ids or ()) if pid})
    rows: list[dict] = []
    for i in range(0, len(ids), 100):
        rows.extend((sb.table("projects").select("id, name, brand, default_params")
                       .in_("id", ids[i:i + 100]).execute()).data or [])
    return rows


def score_comments_metrics_since(sb, since: str) -> list[dict]:
    """``since`` 之后 score_comments 的只读调用留痕(``batch_metrics``, CLI 清点评论判定接入范围用)。"""
    out: list[dict] = []
    for r in _paged(lambda off, lim: (
            sb.table("batch_metrics").select("id, project_id, created_at, meta")
              .eq("meta->>mode", TOOL_CALL_MODE).eq("meta->>tool", "score_comments")
              .gte("created_at", since).order("id").range(off, off + lim - 1))):
        meta = _as_params(r.get("meta"))
        if meta.get("mode") == TOOL_CALL_MODE and meta.get("tool") == "score_comments":
            out.append({"id": r.get("id"), "project_id": r.get("project_id"),
                        "created_at": r.get("created_at"), "meta": meta})
    return out


def projects_written_since(sb, since: str) -> list[dict]:
    """``since`` 之后存过稿子的项目(``batches.created_at``), 每个带这段时间的批次数(core.projects_missing_judge 用)。

    只取 batches 的两列翻页, 再按 id 分块取项目行: 这是 CLI 才跑的清点, 不在写手的调用路径上。按 id 翻页(唯一)。
    回 ``[{"id", "name", "brand", "default_params", "batches"}]``, 批次多的在前。"""
    counts: dict[str, int] = {}
    for r in _paged(lambda off, lim: (
            sb.table("batches").select("id, project_id").gte("created_at", since)
              .order("id").range(off, off + lim - 1))):
        if r.get("project_id"):
            counts[r["project_id"]] = counts.get(r["project_id"], 0) + 1
    rows = projects_by_ids(sb, list(counts))
    for row in rows:
        row["batches"] = counts.get(row["id"], 0)
    rows.sort(key=lambda row: (-row["batches"], str(row.get("name") or "")))
    return rows


def recent_batch_count(sb, project_id: str, *, days: int = 14, now: datetime | None = None) -> int:
    """近 ``days`` 天这个项目真实产出的成稿批次数(D-232 W3): 排除 TV 补录副本(``params.source == "ingest"``)。
    只读 batches, 不在写手热路径上(open_project 只在项目还没有 ready 背景卡时才问这一次)。"""
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=max(1, int(days)))).isoformat()
    count = 0
    for r in _paged(lambda off, lim: (
            sb.table("batches").select("id, created_at, params")
              .eq("project_id", project_id).gte("created_at", since)
              .order("id").range(off, off + lim - 1))):
        params = _as_params(r.get("params"))
        if str(params.get("source") or "") == "ingest":
            continue
        count += 1
    return count


def tv_map_upsert(sb, tv_project_id: str, project_id: str, *,
                  ingest_target: bool, note: str = "") -> None:
    sb.table("tv_project_map").upsert(
        {"tv_project_id": tv_project_id, "project_id": project_id,
         "ingest_target": bool(ingest_target), "note": note or ""},
        on_conflict="tv_project_id,project_id").execute()


def tv_projects_of(sb, project_id: str) -> list[dict]:
    """这个写作台项目对着哪几个 TV 项目(``tv_project_map``, migrations/009)。

    入库判定(core._judge_project_context)用: judge 的数据出境口径按 **TV 的项目号**
    (``SPX_phase1`` 这种)走, 写作台自己的 UUID 在 TV 那边认不出来。异常原样上抛,
    由调用方决定怎么记。
    """
    return list((sb.table("tv_project_map")
                 .select("tv_project_id, project_id, ingest_target")
                 .eq("project_id", project_id).execute()).data or [])


def tv_project_categories(sb, tv_project_ids: list[str]) -> dict[str, str]:
    """TV 项目号 → 品类(``truth_vault.projects.category``, TV 的受控词表)。

    读不到就回 ``{}``、**不抛**: 品类只是给 judge 的附加信息(出境口径以项目号为准,
    judge 自己也认得项目), 拿不到就只发项目号。

    ⚠️ 这是本仓第一处直接经 PostgREST 读 ``truth_vault`` 的地方(009 读笔记走的是
    SECURITY DEFINER 的 RPC)。能这么读的前提有两条, 都是 TV 那边的现状、不是本仓能保证的:
    Supabase 的 Exposed schemas 里有 ``truth_vault``(TV 的脚本全靠它), 以及 TV
    ``notes_v1_2.sql`` 给 service_role 发的表级 GRANT。任何一条不在, 这里安静地回 ``{}``
    并记一行 WARN —— 判定照常, 只是少了品类。

    ⚠️ ``schema()`` 交回来的那个 client 用完【不关】(codex review P2 on #92)。它是谁的、
    关了会连累谁, 由 supabase-py / postgrest-py 的版本决定, 不由本函数决定:

      · 锁文件钉的 supabase 2.30 / postgrest 2.30(实测): ``schema()`` 每次新建一个
        SyncPostgrestClient, 带**自己的** httpx.Client, 关它不碍父 client 的事;
      · 但 requirements.txt 放行的 ``supabase>=2.0,<3.0`` 里还有另一种: supabase 2.10 +
        postgrest 0.18 的 ``schema()`` 是把父 client 自己那个 postgrest 的 profile 头改掉、
        再把**它本身**交回来 —— 同一个对象、同一个 session。在那里关 ``pg.session`` 就是关掉
        父 client 的连接: 紧接着的 ``insert_commit_metrics``(以及之后任何 ``sb.table(...)``)
        全部失败, 而那一步的异常是被吞掉的, 指标就这样静默丢了。

    所以连接的生命周期留给持有它的一方。2.30 下这个一次性 client 随函数返回不再有人引用,
    由 GC 回收(socket 回收时关闭) —— 与 ``core.sb()`` 每次工具调用新建、同样从不显式关的
    service client 是同一种生命周期, 不比现状多漏。⚠️ 那种老版本里 ``schema()`` 还会把父
    client 之后的查询**都切到 truth_vault**, 不关也救不回来; 锁文件不许退回那里 ——
    ``tests/test_deskcore_commit_judge.py`` 用真的 supabase 客户端钉着「查完品类, 父 client
    照常能往 autowriter 写」。
    """
    ids = sorted({str(t) for t in tv_project_ids if t})
    if not ids or not callable(getattr(sb, "schema", None)):
        return {}
    try:
        rows = (sb.schema("truth_vault").table("projects").select("project_id, category")
                .in_("project_id", ids).execute()).data or []
    except Exception as exc:                           # noqa: BLE001 — 附加信息, 读不到就不带
        logger.warning("tv project category lookup failed (%s): %s",
                       ids, f"{type(exc).__name__}: {exc}"[:200])
        return {}
    return {str(r["project_id"]): str(r["category"]) for r in rows
            if isinstance(r, dict) and r.get("project_id") and r.get("category")}


# ══════════════════════════════════════════════════════════════════════
# angle cards v2 的读数(§4 表里的 ①–⑦、⑨): 全是 SELECT, 翻页、只取要的列, 聚合在 Python 里做
# ══════════════════════════════════════════════════════════════════════
# 纪律同 tv_project_categories: 直接经 PostgREST 读 truth_vault(Exposed schemas + TV 的表级 GRANT 是前提, 不是本仓
# 能保证的)。所以这一组【读不到就回 None、不抛】, 记一行 WARN —— 发牌和简报照常出, 退回缓存 / 快照 / 通用配比
# (priors 管)。None 和 [] 是两回事: [] 是真的没有, None 是这一次读不到, 调用方据此决定要不要用旧缓存。
# 一页之内也可能被服务端的 db-max-rows 钳短, 所以都按「拿到空页才收工」(_paged 的那条纪律), offset / 游标按实收行数走。

TV_OUTCOME_COLS = ("note_id, project_id, publish_time, content_format, emotional_lever, human_truth_archetype, "
                   "emotional_intensity, trend_dependencies, tier, comments_count, data_quality_flags")
TV_OUTCOMES_PAGE = 1000
TV_OUTCOMES_MAX_PAGES = 15          # 全库 ~7k 条, 15 页是两倍余量; 到顶记 WARN
TV_TITLE_ANSWERS_MAX_PAGES = 10     # title_is_question ~5.8k 行
TV_PROFILE_PAGE = 200               # 带 raw_content, 一页小一点
TV_PROFILE_CAP = 1000               # 一个写作台项目 60 天最多的也就三百来篇
NOTE_ANSWERS_CHUNK = 100            # 一次 .in_() 带这么多个 id, URL 不会过长
EXTERNAL_SLICE_DAYS = 45
EXTERNAL_SLICE_PAGE = 500
EXTERNAL_SLICE_CAP = 2000           # 一个品类现在两百来条
_EXTERNAL_COLS = "note_id, category, title, comments, liked, collected, fetched_at, ad_like, has_product"


def _tv_warn(what: str, exc: Exception) -> None:
    logger.warning("%s failed: %s", what, f"{type(exc).__name__}: {exc}"[:200])


def _keyset(fetch, *, max_pages: int, what: str) -> list[dict] | None:
    """按 note_id 游标翻页: ``fetch(after)`` 回一页(升序), None 表示这一页读挂了 → 整个回 None(半张表比没有更糟:
    少掉的那一截是按 id 排的, 会偏)。到 ``max_pages`` 还没读到空页就停, 记 WARN, 交回已读到的。"""
    out: list[dict] = []
    after: str | None = None
    for _ in range(max(int(max_pages), 1)):
        page = fetch(after)
        if page is None:
            return None
        if not page:
            return out
        out.extend(page)
        nxt = page[-1].get("note_id")
        if nxt is None or str(nxt) == after:
            logger.warning("%s: keyset cursor did not advance (after=%s); stopping", what, after)
            return out
        after = str(nxt)
    logger.warning("%s: stopped at %d pages (%d rows); the rest is not read", what, max_pages, len(out))
    return out


def tv_notes_outcomes_page(sb, *, after: str | None = None, limit: int = TV_OUTCOMES_PAGE) -> list[dict] | None:
    """① 全库笔记的结果表的一页(按 note_id 升序, 从 ``after`` 之后): 只取打标签、算起量用的那几列, 不取正文和标题。
    没有 publish_time 的不要(算不了窗口、也算不了"发出三天")。读挂了回 None。"""
    try:
        q = (sb.schema("truth_vault").table("notes").select(TV_OUTCOME_COLS)
               .not_.is_("publish_time", "null"))
        if after:
            q = q.gt("note_id", after)
        return list(q.order("note_id").limit(max(int(limit), 1)).execute().data or [])
    except Exception as exc:                            # noqa: BLE001
        _tv_warn("tv notes outcomes page", exc)
        return None


def tv_notes_outcomes(sb, *, max_pages: int = TV_OUTCOMES_MAX_PAGES,
                      page: int = TV_OUTCOMES_PAGE) -> list[dict] | None:
    """① 整张结果表(``tv_notes_outcomes_page`` 一页页读完)。任何一页读挂了回 None。"""
    return _keyset(lambda after: tv_notes_outcomes_page(sb, after=after, limit=page),
                   max_pages=max_pages, what="tv notes outcomes")


def tv_title_answers_page(sb, *, offset: int = 0, limit: int = PAGE) -> list[dict] | None:
    """② TV 笔记在 ``title_is_question`` 上的答案的一页: ``[{subject_id, answer, extracted_at}]``。

    一篇可能有好几行(Jev 换过抽取器各答一遍), 所以按 offset 翻, 排序用剩下的主键列(subject_id, 题目版本,
    extractor) —— subject_type / run_tag / question_id 都钉死了, 这三列排出来唯一, 翻页不漏不重。读挂了回 None。"""
    try:
        return list((sb.schema("truth_vault").table("note_feature_answers")
                       .select("subject_id, answer, extracted_at")
                       .eq("subject_type", "note").eq("run_tag", "primary").eq("question_id", "title_is_question")
                       .order("subject_id").order("question_version").order("extractor")
                       .range(max(int(offset), 0), max(int(offset), 0) + max(int(limit), 1) - 1)
                       .execute()).data or [])
    except Exception as exc:                            # noqa: BLE001
        _tv_warn("tv title answers page", exc)
        return None


def _latest_answer(best: dict, key, row: dict) -> None:
    """``best[key] = (抽取时间, 答案)``, 只留最后抽的那一行; 空答案(无效)不算。按时间比, 不按字符串。"""
    ans = str(row.get("answer") or "").strip()
    if not ans:
        return
    at = _ts(row.get("extracted_at")) or datetime.min.replace(tzinfo=timezone.utc)
    if key not in best or at >= best[key][0]:
        best[key] = (at, ans)


def tv_title_answers(sb, *, max_pages: int = TV_TITLE_ANSWERS_MAX_PAGES,
                     page: int = PAGE) -> dict[str, str] | None:
    """② ``{note_id: "是" | "否"}``: 每篇取最后抽的那个有效答案。任何一页读挂了回 None; 到 ``max_pages`` 记 WARN。"""
    best: dict[str, tuple[datetime, str]] = {}
    offset = 0
    for _ in range(max(int(max_pages), 1)):
        rows = tv_title_answers_page(sb, offset=offset, limit=page)
        if rows is None:
            return None
        if not rows:
            break
        for r in rows:
            if r.get("subject_id"):
                _latest_answer(best, str(r["subject_id"]), r)
        offset += len(rows)
    else:
        logger.warning("tv title answers: stopped at %d pages (%d rows); the rest is not read", max_pages, offset)
    return {k: v[1] for k, v in best.items()}


def tv_projects_meta(sb) -> dict[str, dict] | None:
    """③ ``{TV 项目号: {"category": TV 品类 | None, "brand_key": 项目号 "_" 前那一截}}``。一次请求(全库二十来个项目)。
    品牌按项目号前缀认(AAA_phase1 / AAA_phase2 是同一个品牌的两期), 不读 projects.brand —— 那是客户品牌名,
    这里用不着。读挂了回 None。"""
    try:
        rows = (sb.schema("truth_vault").table("projects").select("project_id, category")
                  .order("project_id").limit(PAGE).execute()).data or []
    except Exception as exc:                            # noqa: BLE001
        _tv_warn("tv projects meta", exc)
        return None
    out: dict[str, dict] = {}
    for r in rows:
        pid = str(r.get("project_id") or "")
        if pid:
            out[pid] = {"category": r.get("category") or None, "brand_key": pid.split("_", 1)[0]}
    return out


def tv_notes_profile(sb, tv_ids, since) -> list[dict] | None:
    """④ 写作台项目对着的这几个 TV 项目、``since`` 之后发的笔记: ① 的列再加 title 和 raw_content(近期笔记的
    notes.title 全是 NULL, 标题只在 raw_content 的【标题】那一行, 见 vocab.note_title)。正文只在进程里用来分标题
    句式, 不往外给。按 note_id 游标翻, 最多 TV_PROFILE_CAP 行。没有 TV 项目回 []; 读挂了回 None。"""
    ids = sorted({str(t) for t in (tv_ids or ()) if t})
    if not ids:
        return []
    since_s = since.isoformat() if isinstance(since, datetime) else str(since)

    def fetch(after):
        try:
            q = (sb.schema("truth_vault").table("notes").select(TV_OUTCOME_COLS + ", title, raw_content")
                   .in_("project_id", ids).gte("publish_time", since_s))
            if after:
                q = q.gt("note_id", after)
            return list(q.order("note_id").limit(TV_PROFILE_PAGE).execute().data or [])
        except Exception as exc:                        # noqa: BLE001
            _tv_warn("tv notes profile", exc)
            return None
    return _keyset(fetch, max_pages=-(-TV_PROFILE_CAP // TV_PROFILE_PAGE), what="tv notes profile")


def note_answers(sb, ids, qids, *, subject_type: str = "note",
                 run_tag: str = "primary") -> dict[str, dict[str, str]] | None:
    """⑤ / ⑦ 这几篇在这几道特征题上的答案: ``{subject_id: {question_id: answer}}``。同一篇同一题有好几行(换过抽取器、
    题目升过版本)时取最后抽的那一行; 空答案不算; 一个有效答案都没有的篇不在里面。

    TV 自己的笔记是 ``subject_type="note", run_tag="primary"``; Jev 答的外部帖是 ``"external_note", "external"``。
    id 按 NOTE_ANSWERS_CHUNK 个一批 .in_(), 每批里再翻页(100 篇 × 8 题 × 两个抽取器就过 1000 行)。读挂了回 None。"""
    want_ids = list(dict.fromkeys(str(i) for i in (ids or ()) if i))
    want_q = sorted({str(q) for q in (qids or ()) if q})
    if not want_ids or not want_q:
        return {}
    best: dict[tuple[str, str], tuple[datetime, str]] = {}
    try:
        for i in range(0, len(want_ids), NOTE_ANSWERS_CHUNK):
            chunk = want_ids[i:i + NOTE_ANSWERS_CHUNK]
            rows = _paged(lambda off, lim, chunk=chunk: (
                sb.schema("truth_vault").table("note_feature_answers")
                  .select("subject_id, question_id, answer, extracted_at")
                  .eq("subject_type", subject_type).eq("run_tag", run_tag)
                  .in_("question_id", want_q).in_("subject_id", chunk)
                  # subject_type / run_tag 钉死了, 剩下这四列就是主键: 排序唯一, 翻页不漏不重
                  .order("subject_id").order("question_id").order("question_version").order("extractor")
                  .range(off, off + lim - 1)))
            for r in rows:
                sid, qid = str(r.get("subject_id") or ""), str(r.get("question_id") or "")
                if sid and qid in want_q:
                    _latest_answer(best, (sid, qid), r)
    except Exception as exc:                            # noqa: BLE001
        _tv_warn(f"note answers ({subject_type}/{run_tag})", exc)
        return None
    out: dict[str, dict[str, str]] = {}
    for (sid, qid), (_at, ans) in best.items():
        out.setdefault(sid, {})[qid] = ans
    return out


def external_slice(sb, category: str, *, days: int = EXTERNAL_SLICE_DAYS) -> list[dict] | None:
    """⑥ 这个外部品类近 ``days`` 天抓到的帖(truth_vault.external_notes): 只取算速度、做筛选要的列。标题只在进程里用来
    分句式和挡我们自己的品牌词, 不往外给; 不取正文。没有品类回 []; 读挂了回 None。"""
    cat = str(category or "").strip()
    if not cat:
        return []
    since = iso_ago(max(int(days), 1))

    def fetch(after):
        try:
            q = (sb.schema("truth_vault").table("external_notes").select(_EXTERNAL_COLS)
                   .eq("category", cat).gte("fetched_at", since))
            if after:
                q = q.gt("note_id", after)
            return list(q.order("note_id").limit(EXTERNAL_SLICE_PAGE).execute().data or [])
        except Exception as exc:                        # noqa: BLE001
            _tv_warn("external slice", exc)
            return None
    return _keyset(fetch, max_pages=-(-EXTERNAL_SLICE_CAP // EXTERNAL_SLICE_PAGE), what="external slice")


# 投了薯条、却没标 paid_promoted 的帖(2026-11-03): TV 的 v_paid_boost_events 认出来的投流事件(service_role 读得到, 有
# note_id 列)。这些帖不算干净(priors.is_clean), 不进起量标签、不当起量帖、不进简报的 working 一栏。视图每读一次都要算一遍
# (生产 ~0.5 秒), 所以只经 priors.paid_boosted 那份进程缓存读(复审), 别在别处直接调。唯一的例外是回流闸
# (core._tv_gate): 缓存里拿不到(读挂之后的退避里)时它自己直接再读一次 —— 每晚一个进程连着判所有 TV 项目, 不能因为
# 一次读挂整晚都不判。
PAID_BOOST_MAX_PAGES = 10


def tv_paid_boost_note_ids(sb) -> set[str] | None:
    """``{note_id}``: truth_vault.v_paid_boost_events 里出现过的帖(投流事件, 不论 paid_promoted 标没标)。
    视图不在 / 没权限 / 读挂了回 None(调用方记 WARN、照原来的口径算); 不抛。不满一页就是读完了 —— 不再多读一页空的
    (复审: 原来要读到空页才停, 视图每次都多算一遍)。"""
    out: set[str] = set()
    try:
        for i in range(PAID_BOOST_MAX_PAGES):
            rows = (sb.schema("truth_vault").table("v_paid_boost_events").select("note_id")
                      .order("note_id").range(i * PAGE, (i + 1) * PAGE - 1).execute()).data or []
            out.update(str(r["note_id"]) for r in rows if r.get("note_id"))
            if len(rows) < PAGE:
                break
        else:
            logger.warning("tv paid boost events: stopped at %d pages (%d notes)", PAID_BOOST_MAX_PAGES, len(out))
    except Exception as exc:                            # noqa: BLE001
        _tv_warn("tv paid boost events", exc)
        return None
    return out


# 首图特征(2026-11-16): TV 的 v_first_image_features, 每篇做过首图那一步的帖一行(契约在 TV docs/34 第 6 节)。写作台只在
# 借卡时拿它拼一句封面参考(covernote.build_note)。只取三列: 封面上抄下来的字不在这面视图里, 项目名、模型名这里也不取。
TV_FIRST_IMAGE_VIEW = "v_first_image_features"
FIRST_IMAGE_CHUNK = 200             # in 列表走 URL, 一批不超过 200 个(TV D-080)


def tv_first_image_features(sb, note_ids) -> list[dict] | None:
    """这几篇帖的首图特征: ``[{note_id, usable, answers}]``, 只要 ``usable`` 为真的行。没有行 = 这篇没有封面信息。
    视图不在(TV 的 SQL 没跑)/ 没权限 / 读挂了回 None, 记一行 WARN(不写 note_id); 不抛。没有 id 回 [], 不发请求。"""
    ids = list(dict.fromkeys(str(i) for i in (note_ids or ()) if i))
    if not ids:
        return []
    out: list[dict] = []
    try:
        for i in range(0, len(ids), FIRST_IMAGE_CHUNK):
            chunk = ids[i:i + FIRST_IMAGE_CHUNK]
            rows = (sb.schema("truth_vault").table(TV_FIRST_IMAGE_VIEW).select("note_id, usable, answers")
                      .eq("usable", True).in_("note_id", chunk).execute()).data or []
            out.extend(r for r in rows if isinstance(r, dict))
    except Exception as exc:                            # noqa: BLE001
        _tv_warn("tv first image features", exc)
        return None
    return out


TV_LAYER_CHUNK = 100


def tv_note_layers(sb, note_ids) -> dict[str, str] | None:
    """这几篇 TV 笔记的贴型: ``{note_id: 代号}``(truth_vault.notes.content_layer, 认得出的才放进来; vocab.layer_code)。
    单独一次查询, **不**加进 TV_OUTCOME_COLS: 这一列是 TV 后加的, 库里还没有它的时候整张结果表都会读挂。列不在 / 读挂了回
    None(起量帖不按贴型分档, 和原来一样); 不抛。"""
    ids = list(dict.fromkeys(str(i) for i in (note_ids or ()) if i))
    if not ids:
        return {}
    out: dict[str, str] = {}
    try:
        for i in range(0, len(ids), TV_LAYER_CHUNK):
            chunk = ids[i:i + TV_LAYER_CHUNK]
            rows = (sb.schema("truth_vault").table("notes").select("note_id, content_layer")
                      .in_("note_id", chunk).execute()).data or []
            for r in rows:
                code = vocab.layer_code(r.get("content_layer"))
                if code and r.get("note_id"):
                    out[str(r["note_id"])] = code
    except Exception as exc:                            # noqa: BLE001
        msg = str(exc)
        if "content_layer" in msg and ("does not exist" in msg or "42703" in msg):
            # TV 还没加这一列: 预期之内(TV 那边的迁移跑了就好), 不当故障报
            logger.info("tv note layers: truth_vault.notes.content_layer not there yet; hits stay unlayered")
        else:
            _tv_warn("tv note layers", exc)
        return None
    return out


# ⑨ 写作台写的稿子发出去了没有(project_now.desk、draw-report 的 M2/M3)。和 v_angle_outcomes 同一组对照: 真对上了的
# 几种(tv_lineage 是 TV 自己记的来源, 也算发出去了); ingested 是从 TV 抄回来的副本、ambiguous / unmatched 不知道是哪一篇, 不算。
ADOPTION_LINK_KINDS = frozenset({"body_exact", "title_exact", "fuzzy", "edited", "tv_lineage"})


def _unpublished_lineage_notes(sb, links) -> set[str]:
    """``tv_lineage`` 的那几条对照里, TV 笔记还没有发布信息的 note_id(2026-12-02, export_to_feishu)。

    导进飞书排期表的行带着稿件 ID: 还没发布, TV 夜跑就会把它同步进来, tv-sync 记成 tv_lineage —— 这时它只是排期表里的
    一行, 不算发出去了。只看 tv_lineage: 别的对照种类是按发出去的帖的内容对上的。没有发布信息 = TV 那一行的发布时间和
    发布链接都是空的(排期表里预排的未来日期 TV 也置空; 有一样就算发了: 有的项目的表没有发布时间那一列)。TV 里查不到的
    那几篇(飞书里删了)照旧算。读挂了回空集: 照旧都算, 不因为一次读挂把数算少。"""
    ids = sorted({str(r["note_id"]) for r in links if r.get("match_kind") == "tv_lineage" and r.get("note_id")})
    out: set[str] = set()
    try:
        for i in range(0, len(ids), NOTE_ANSWERS_CHUNK):
            for r in (sb.schema("truth_vault").table("notes").select("note_id, publish_time, publish_url")
                        .in_("note_id", ids[i:i + NOTE_ANSWERS_CHUNK]).limit(PAGE).execute()).data or []:
                if r.get("note_id") and r.get("publish_time") is None and not str(r.get("publish_url") or "").strip():
                    out.add(str(r["note_id"]))
    except Exception as exc:                            # noqa: BLE001
        _tv_warn("desk adoption lineage notes", exc)
        return set()
    return out


def desk_adoption(sb, version_ids) -> dict | None:
    """这几版写作台稿子(一般是近 14 天台账上销账用的 consumed_version_id)发出去了几篇、几篇标题被人改了。

    ``{"versions": 去重后的版数, "published": 对上了 TV 笔记的版数, "title_changed": 其中标题被改过的版数,
       "by_version": {版本 id: {"note_id", "match_kind", "title_changed", "draft_chars", "published_chars"}}}``

    标题改没改看 tv_edit_diffs(013): 还没算出差异的那篇 title_changed 是 None, 不算进 title_changed。差异表读挂了
    照样回发出去的篇数(title_changed 记 None); 对照表读挂了回 None。只数, 不带标题和正文。
    tv_lineage 对上的笔记还没有发布信息的不算发出去(``_unpublished_lineage_notes``: 导进飞书排期表、还没发的行)。"""
    vids = list(dict.fromkeys(str(v) for v in (version_ids or ()) if v))
    out: dict = {"versions": len(vids), "published": 0, "title_changed": 0, "by_version": {}}
    if not vids:
        return out
    found: list[dict] = []
    try:
        for i in range(0, len(vids), NOTE_ANSWERS_CHUNK):
            for r in (sb.table("tv_note_links").select("note_id, version_id, match_kind")
                        .in_("version_id", vids[i:i + NOTE_ANSWERS_CHUNK])
                        .in_("match_kind", sorted(ADOPTION_LINK_KINDS))
                        .order("note_id").limit(PAGE).execute()).data or []:
                if (str(r.get("version_id") or "") in vids and r.get("note_id")
                        and r.get("match_kind") in ADOPTION_LINK_KINDS):
                    found.append(r)
    except Exception as exc:                            # noqa: BLE001
        logger.warning("desk adoption: tv_note_links unreadable: %s", f"{type(exc).__name__}: {exc}"[:200])
        return None
    pending = _unpublished_lineage_notes(sb, found)     # 排期表里还没发的行: 不算发出去
    links: dict[str, dict] = {}
    for r in found:
        if str(r["note_id"]) not in pending:
            links.setdefault(str(r["version_id"]), r)   # 一版对上两条笔记(重复发)只算一篇
    diffs: dict[str, dict] | None = {}
    note_ids = sorted({str(r["note_id"]) for r in links.values()})
    try:
        for i in range(0, len(note_ids), NOTE_ANSWERS_CHUNK):
            for r in (sb.table("tv_edit_diffs")
                        .select("note_id, title_changed, draft_chars, published_chars")
                        .in_("note_id", note_ids[i:i + NOTE_ANSWERS_CHUNK]).limit(PAGE).execute()).data or []:
                if r.get("note_id"):
                    diffs[str(r["note_id"])] = r
    except Exception as exc:                            # noqa: BLE001 — 013 没跑 / 读挂了: 只少了"改没改"
        logger.warning("desk adoption: tv_edit_diffs unreadable: %s", f"{type(exc).__name__}: {exc}"[:200])
        diffs = None
    for vid, link in links.items():
        d = (diffs or {}).get(str(link["note_id"])) or {}
        changed = d.get("title_changed") if diffs is not None and d else None
        out["by_version"][vid] = {"note_id": str(link["note_id"]), "match_kind": link.get("match_kind"),
                                  "title_changed": None if changed is None else bool(changed),
                                  "draft_chars": d.get("draft_chars"), "published_chars": d.get("published_chars")}
    out["published"] = len(out["by_version"])
    out["title_changed"] = sum(1 for v in out["by_version"].values() if v["title_changed"])
    return out



# ── draw-report(angle cards v2 §5.3, 运维 CLI, 只读) ───────────────────────────────────────────────
# 三样都只取 id / 时间 / 结论列: 台账带 dims(含 _draw 记账块); 底稿只取 angle_key 和查重结论(不取标题、正文);
# TV 笔记只取评论数、tier、发布时间和两个标签(内容形式、情绪杠杆)。读挂了回 None, 由 CLI 说读不到。
# 2026-11-11(审计 F1)加了第四样: 销账那一版在「标题是不是问句」上的答案(report_title_answers), 只取答案列。
REPORT_LEDGER_CAP = 20000
REPORT_SNAPSHOT_CAP = 20000


def report_ledger_rows(sb, days: int, project_id: str | None = None,
                       cap: int = REPORT_LEDGER_CAP) -> list[dict] | None:
    """近 ``days`` 天抽的台账行(全部项目, 或只一个), 旧的在前。"""
    since = iso_ago(max(int(days), 1))
    try:
        return _paged(lambda off, lim: _maybe_eq(
            sb.table("angle_ledger").select("id, project_id, " + _LEDGER_WINDOW_COLS.split(", ", 1)[1]),
            "project_id", project_id).gte("drawn_at", since).order("drawn_at").order("id")
            .range(off, off + lim - 1), hard_cap=cap)
    except Exception as exc:                            # noqa: BLE001
        logger.warning("draw report: ledger unreadable: %s", f"{type(exc).__name__}: {exc}"[:200])
        return None


def report_snapshot_verdicts(sb, days: int, project_id: str | None = None,
                             cap: int = REPORT_SNAPSHOT_CAP) -> list[dict] | None:
    """近 ``days`` 天查重时记下的底稿里带 angle_key 的那些: 只取 项目 / angle_key / 结论 / 时间(D1 用)。018 没跑回 []。"""
    since = iso_ago(max(int(days), 1))
    try:
        return _paged(lambda off, lim: _maybe_eq(
            sb.table("draft_snapshots").select("id, project_id, angle_key, status, checked_at"),
            "project_id", project_id).gte("checked_at", since).not_.is_("angle_key", "null")
            .order("checked_at").order("id").range(off, off + lim - 1), hard_cap=cap)
    except Exception as exc:                            # noqa: BLE001
        if snapshots_table_missing(exc):
            return []
        logger.warning("draw report: draft_snapshots unreadable: %s", f"{type(exc).__name__}: {exc}"[:200])
        return None


def report_note_outcomes(sb, note_ids) -> dict[str, dict] | None:
    """这几篇 TV 笔记的评论数、tier、发布时间(M5 / M6), 和 TV 给它打的内容形式、情绪杠杆标签(牌面对不对得上,
    drawreport 的 a_form / a_lever): ``{note_id: {...}}``。读挂了回 None。"""
    ids = sorted({str(i) for i in (note_ids or ()) if i})
    out: dict[str, dict] = {}
    try:
        for i in range(0, len(ids), NOTE_ANSWERS_CHUNK):
            chunk = ids[i:i + NOTE_ANSWERS_CHUNK]
            for r in (sb.schema("truth_vault").table("notes")
                        .select("note_id, project_id, content_format, emotional_lever, publish_time, "
                                "comments_count, tier")
                        .in_("note_id", chunk).limit(PAGE).execute()).data or []:
                if r.get("note_id"):
                    out[str(r["note_id"])] = r
    except Exception as exc:                            # noqa: BLE001
        _tv_warn("draw report notes", exc)
        return None
    return out


def report_title_answers(sb, version_ids) -> dict[str, str] | None:
    """这几版写作台稿子在「标题是不是问句」上答了什么(drawreport 的 a_title): ``{版本 id: "是" / "否"}``, 没答的不在里面。

    和简报的 recent_structure 同一个读法(``_feature_answers``: 只认 Jev 的行、题目版本要对得上、同一题几行取最后抽的),
    只取答案列, 不取 evidence(那是稿子原文片段)。读挂了回 None。"""
    from . import structure
    qid = "title_is_question"
    ver, _label, allowed = structure.QUESTIONS[qid]
    vids = sorted({str(v) for v in (version_ids or ()) if v})
    out: dict[str, str] = {}
    try:
        for i in range(0, len(vids), STRUCTURE_VERSIONS_MAX):
            got = _feature_answers(sb, vids[i:i + STRUCTURE_VERSIONS_MAX], {qid: (ver, allowed)},
                                   structure.BANK_VERSION)
            out.update({vid: a[qid] for vid, a in got.items() if a.get(qid)})
    except Exception as exc:                            # noqa: BLE001
        _tv_warn("draw report title answers", exc)
        return None
    return out


# ── lesson-exposure(2026-11-15, 运维 CLI, 只读): 哪张经验卡被几批稿子看到过、那几批发出去的帖里有几篇起量 ──────────
# 批次这一读也翻页翻到窗口读完(W-62 复核 on aw#187, 同下面 report_tool_calls): 原来到 5000 个就静默停下、回最早的那一段,
# 曝光表和 W-62 两组都当成读全了 —— 后面几天看着一批都没有。REPORT_EXPOSURE_BATCH_CEILING 只是防跑飞的安全上限: 窗口里的
# 批次比它多时回 truncated=True, 靠批次算的那几层标「不全」。碰到了就把窗口改小(--since / --until / --days)或者加 --project。
REPORT_EXPOSURE_BATCH_CEILING = 100_000


def report_exposure_batches(sb, days: int, project_id: str | None = None,
                            ceiling: int = REPORT_EXPOSURE_BATCH_CEILING, *, since: str | None = None,
                            until: str | None = None) -> tuple[list[dict], bool] | None:
    """近 ``days`` 天写作台自己建的 batch(存档的和底稿转正的; 补录副本、只由写手手改版转正的不算): 回 ``(rows, truncated)``,
    rows 是 ``[{"id", "project_id", "created_at", "exposure", "flywheel_arm"}]``, 旧的在前。``exposure`` 是
    ``params.lesson_exposure``: dict = 记下了; None = 那一批不知道(进程重启过 / 没借过卡); 没有这个键的(这个功能之前的批次)记
    ``"absent"``。``flywheel_arm``(W-62 周报数探索臂的项目天用): 那一批记的臂, 不是字就是 None。读挂了回 None。

    ``since`` / ``until``(UTC 的 ISO 时刻, W-62 周报按北京日给的窗口): 给了 ``since`` 就不看 ``days``; ``until`` 不含。

    翻页翻到窗口读完(同 ``report_tool_calls``): 库里筛出来的行超过 ``ceiling``(安全上限)时只回最早的那一段、``truncated``
    是 True —— 调用方必须把靠这些批次算的那几层标成不全, 不能当读全了(W-62 复核 on aw#187)。多要一行(``ceiling + 1``)来
    判断后面还有没有, 不靠「正好拿满」猜。逐页摘, 原样的 params 不攒着。"""
    since = since or iso_ago(max(int(days), 1))
    limit = max(int(ceiling), 0)
    out: list[dict] = []
    taken = 0
    try:
        def _q(off, lim):
            q = (_maybe_eq(sb.table("batches").select("id, project_id, created_at, params"), "project_id", project_id)
                 .eq("params->>source", "deskcore")     # 在库里就筛(同 desk_batches_since): 补录、界面生成的批次不占上限(Codex on #161)
                 .gte("created_at", since))
            if until:
                q = q.lt("created_at", until)
            return q.order("created_at").order("id").range(off, off + lim - 1)
        for page in _paged_iter(_q, hard_cap=limit + 1):
            for r in page:
                taken += 1
                if taken > limit:                       # 第 ceiling + 1 行: 只用来知道后面还有, 不收
                    break
                params = _as_params(r.get("params"))
                if not r.get("id") or params.get("source") != "deskcore":
                    continue
                if params.get("via") == "record_edit":
                    # 只由 record_edit 记下的写手手改版转正的(2026-11-26): 是人写的字, 故意不记 lesson_exposure —— 不跳过的话
                    # 没有这个键, 会被当成「这个功能之前的批次」, 每晚越攒越多(复审 11-26)
                    continue
                exposure = params.get(SNAPSHOT_EXPOSURE_COL, "absent")
                arm = params.get("flywheel_arm")
                out.append({"id": str(r["id"]), "project_id": str(r.get("project_id") or ""),
                            "created_at": r.get("created_at"),
                            "exposure": exposure if isinstance(exposure, dict) or exposure == "absent" else None,
                            "flywheel_arm": arm if isinstance(arm, str) else None})
    except Exception as exc:                            # noqa: BLE001
        # 只记异常类型(W-62 周报的窗口也走这一读): PostgREST 的报错原文里可能带着行的内容
        logger.warning("lesson exposure report: batches unreadable (%s)", type(exc).__name__)
        return None
    truncated = taken > limit
    if truncated:
        logger.warning("lesson exposure report: batches hit the safety ceiling (%d); the readout marks them incomplete",
                       limit)
    return out, truncated


# ── W-62 两组的周报(docs/deskcore.md §3.44, 运维 CLI ``lesson-exposure``, 只读) ───────────────────────────────────
# 两样新读的都只回整数、布尔和 ASCII 的词: 改稿差异只取几个计数列(不取标题、原句), 调用留痕只取 meta 里那几块、再过一遍
# calllog._clean。读挂了回 None(周报里那一层写「读不到」), 日志只记异常类型 —— PostgREST 的报错原文里可能带着行的内容。
# 调用留痕那两读翻页翻到窗口读完为止(Codex on aw#187: 原来到 2 万行就静默停下、回最早的那一段, 周报当成读全了 —— 后面
# 几天看着一次调用都没有, 漏了也看不出来)。REPORT_TOOL_CALL_CEILING 只是防跑飞的安全上限: 窗口里的行比它多时不截一段
# 冒充读全, 而是明说没读全(report_tool_calls 回 truncated=True; report_scored_posts_before 认不全就回 None), 周报那几层
# 标「不全」。碰到了就把窗口改小(--since / --until)或者加 --project。
REPORT_TOOL_CALL_CEILING = 100_000
_REPORT_CALL_KEYS = ("tool", "outcome", "w62", "comments", "rules")
# 调用留痕按调用的那一刻归(Codex on aw#187): 一行的 created_at 是 calllog 的后台线程把它写进库的那一刻, 在回包之后 —— 北京
# 23:59:59 的一次 check_rules 记了 w62.g = give, 0 点之后才写进库, 按 created_at 就落进第二天(双号那天)那一组。calllog 从
# 2026-12-01 起在 meta 里记 called_at(调用开始那一刻, UTC 的 epoch 秒): 窗口和按天归都按它, 没有它的旧行照旧按 created_at。
# 记了 W-62 组的那几行另有 w62_at(那一组是哪一刻定的, 复审 on aw#187): comments_for 的组在调用最后一步才定, 23:59:58 开始、
# 0 点之后才定组的一次记的是第二天的组 —— 按 called_at 归就把双号那天的「没给」记到单号那天。有 w62_at 就先按它。
# 库里先按 created_at 筛, 上头多读 REPORT_CALL_INSERT_SLACK(调用之后这么久还没写进库的那几行, 和原来一样不在窗口里), 读回来
# 再按调用的那一刻筛一遍。写进库不会早于调用, 下头不用多读。
REPORT_CALL_INSERT_SLACK = timedelta(hours=1)


def _call_at(created_at, called_at, w62_at=None) -> tuple[datetime | None, bool]:
    """一行调用留痕算哪一刻: ``(时刻, 是不是调用里记下的那一刻)``。先认 ``meta.w62_at``(这一次的组定下来的那一刻), 再认
    ``meta.called_at``(调用开始的那一刻), 都是 epoch 秒; 都没有(旧行)用 ``created_at``; 都认不出是 ``(None, False)``。"""
    for v in (w62_at, called_at):
        if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 10 ** 11:
            return datetime.fromtimestamp(v, timezone.utc), True
    return _ts(created_at) if created_at else None, False


def _int0(v) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else 0


def report_edit_diffs(sb, version_ids) -> dict[str, dict] | None:
    """这几版稿子发出去以后人改了多少(``tv_edit_diffs``, 013 / 014): ``{版本 id: {"rev", "changed", "title_changed",
    "removed", "added", "edited"}}``, 值只有整数和布尔。一版对上两条笔记(重复发)只取一条(按 note_id 排的第一条,
    同 desk_adoption)。还没算出差异的版本不在里面。只取这几列, 标题、原句一样不取。读挂了回 None。"""
    vids = sorted({str(v) for v in (version_ids or ()) if v})
    out: dict[str, dict] = {}
    try:
        for chunk in db._in_chunks(vids, NOTE_ANSWERS_CHUNK):
            for r in _paged(lambda off, lim, _c=chunk: (
                    sb.table("tv_edit_diffs")
                    .select("version_id, diff_rev, changed, title_changed, removed_count, added_count, edited_count")
                    .in_("version_id", _c).order("note_id").range(off, off + lim - 1))):
                vid = str(r.get("version_id") or "")
                if vid in out or not vid:
                    continue
                out[vid] = {"rev": _int0(r.get("diff_rev")), "changed": r.get("changed") is True,
                            "title_changed": r.get("title_changed") is True, "removed": _int0(r.get("removed_count")),
                            "added": _int0(r.get("added_count")), "edited": _int0(r.get("edited_count"))}
    except Exception as exc:                            # noqa: BLE001
        logger.warning("w62 report: tv_edit_diffs unreadable (%s)", type(exc).__name__)
        return None
    return out


def report_tool_calls(sb, since: str, until: str, tools, project_id: str | None = None,
                      ceiling: int = REPORT_TOOL_CALL_CEILING) -> tuple[list[dict], bool] | None:
    """``[since, until)`` 里这几个工具的调用留痕(``batch_metrics``, ``meta.mode = 'tool_call'``, calllog): 回
    ``(rows, truncated)``, rows 是 ``[{"at", "tool", "meta"}]``, 按写进库的先后。``at`` 是这一次的 W-62 组定下来的那一刻
    (``meta.w62_at``; 复审 on aw#187), 没有就是调用开始的那一刻(``meta.called_at``, 2026-12-01 起有; Codex on aw#187), 旧行
    都没有就是写进库的那一刻(``created_at``, 原样的串); 窗口也按它算(见 REPORT_CALL_INSERT_SLACK)。``meta`` 只留 tool / outcome / w62 / comments / rules 这几块, 再过一遍 ``calllog._clean`` ——
    只剩整数、布尔和 ASCII 的词。``project_id`` 给了只看这个项目(那一列只在调用成了的时候有)。读挂了回 None。

    翻页翻到窗口读完(同 ``fingerprints`` 回 ``(rows, truncated)``): 窗口里的行超过 ``ceiling``(安全上限)时只回最早的
    ``ceiling`` 行、``truncated`` 是 True —— 调用方必须把靠这些行算的那几层标成不全, 不能当读全了(Codex on aw#187)。
    多要一行(``ceiling + 1``)来判断后面还有没有, 不靠「正好拿满」猜。逐页摘, 原样的 meta 不攒着。"""
    from . import calllog
    names = sorted({str(t) for t in (tools or ()) if t})
    if not names:
        return [], False
    limit = max(int(ceiling), 0)
    out: list[dict] = []
    taken = 0
    lo, hi = _ts(since), _ts(until)
    read_until = (hi + REPORT_CALL_INSERT_SLACK).isoformat() if hi is not None else until
    try:
        for page in _paged_iter(lambda off, lim: _maybe_eq(
                sb.table("batch_metrics").select("id, created_at, meta"), "project_id", project_id)
                .eq("meta->>mode", TOOL_CALL_MODE).in_("meta->>tool", names)
                .gte("created_at", since).lt("created_at", read_until)
                .order("created_at").order("id").range(off, off + lim - 1), hard_cap=limit + 1):
            for r in page:
                taken += 1
                if taken > limit:                       # 第 ceiling + 1 行: 只用来知道后面还有, 不收
                    break
                meta = _as_params(r.get("meta"))
                tool = meta.get("tool")
                if meta.get("mode") != TOOL_CALL_MODE or tool not in names:
                    continue
                at, called = _call_at(r.get("created_at"), meta.get("called_at"), meta.get("w62_at"))
                if at is None or (lo is not None and at < lo) or (hi is not None and at >= hi):
                    continue                            # 调用的那一刻不在窗口里(多读的那一段、或者调用在窗口开头之前)
                clean = calllog._clean({k: meta[k] for k in _REPORT_CALL_KEYS if k in meta})
                out.append({"at": at.isoformat() if called else str(r.get("created_at") or ""), "tool": tool,
                            "meta": clean if isinstance(clean, dict) else {}})
    except Exception as exc:                            # noqa: BLE001
        logger.warning("w62 report: tool-call rows unreadable (%s)", type(exc).__name__)
        return None
    truncated = taken > limit
    if truncated:
        logger.warning("w62 report: tool-call rows hit the safety ceiling (%d); the readout marks them incomplete", limit)
    return out, truncated


def report_scored_posts_before(sb, post8s, before: str, project_id: str | None = None,
                               ceiling: int = REPORT_TOOL_CALL_CEILING) -> set[str] | None:
    """这几篇帖(``post8``)在 ``before`` 之前有没有判过评论(``score_comments`` 的调用留痕, 不管是不是 W-62 之后): 回判过的
    那几个 post8。W-62 周报每篇帖只取【第一次】score_comments; 窗口(连往前多读的 12 小时)里看到的那一次不一定是那篇的
    第一次 —— 更早判过的, 整篇不进(不然后来那次重判会被当成第一次, 同一篇也会在两周的周报里各算一回)。

    只在库里按 mode / tool / post8 / created_at 筛, 读回来只认 ``meta.comments.post8`` 这一个词。``project_id`` 同
    ``report_tool_calls``。读挂了回 None(周报里「每篇帖第一次」那一列写读不到), 日志只记异常类型。
    每一段 post8 翻页翻到都找到了或者读完为止; 一段里读了 ``ceiling`` 行还有、又还有没找到的, 认不全 —— 回 None(同读不到),
    不把没找到的当成「之前没判过」(Codex on aw#187, 同 report_tool_calls)。"""
    from . import calllog
    wanted = sorted({p for p in (post8s or ()) if isinstance(p, str) and calllog._WORD.fullmatch(p)})
    if not wanted:
        return set()
    limit = max(int(ceiling), 0)
    found: set[str] = set()
    try:
        for chunk in db._in_chunks(wanted, NOTE_ANSWERS_CHUNK):
            todo, taken = set(chunk), 0
            for page in _paged_iter(lambda off, lim, _c=chunk: _maybe_eq(
                    sb.table("batch_metrics").select("id, created_at, meta"), "project_id", project_id)
                    .eq("meta->>mode", TOOL_CALL_MODE).eq("meta->>tool", "score_comments")
                    .in_("meta->comments->>post8", _c).lt("created_at", before)
                    .order("created_at").order("id").range(off, off + lim - 1), hard_cap=limit + 1):
                for r in page[:max(limit - taken, 0)]:
                    meta = _as_params(r.get("meta"))
                    com = meta.get("comments") if isinstance(meta.get("comments"), dict) else {}
                    if (meta.get("mode") == TOOL_CALL_MODE and meta.get("tool") == "score_comments"
                            and com.get("post8") in todo):
                        found.add(com["post8"])
                        todo.discard(com["post8"])
                taken += len(page)
                if not todo:                            # 这一段的都找到了, 后面的行不用再读
                    break
            if todo and taken > limit:
                logger.warning("w62 report: earlier score_comments rows hit the safety ceiling (%d); "
                               "first scores marked incomplete", limit)
                return None
    except Exception as exc:                            # noqa: BLE001
        logger.warning("w62 report: earlier score_comments rows unreadable (%s)", type(exc).__name__)
        return None
    return found


def report_batch_versions(sb, batch_ids) -> dict[str, list[str]] | None:
    """这几个 batch 各有哪些版本(每个 item 的全部版本): ``{batch_id: [version_id…]}``。只取 id。读挂了回 None。"""
    ids = list(dict.fromkeys(str(b) for b in (batch_ids or ()) if b))
    out: dict[str, list[str]] = {b: [] for b in ids}
    try:
        items: list[dict] = []
        for chunk in db._in_chunks(ids, 100):
            items += _paged(lambda off, lim, _c=chunk: (
                sb.table("items").select("id, batch_id").in_("batch_id", _c).order("id").range(off, off + lim - 1)))
        batch_of = {str(it["id"]): str(it["batch_id"]) for it in items if it.get("id") and it.get("batch_id")}
        for chunk in db._in_chunks(list(batch_of), 100):
            for v in _paged(lambda off, lim, _c=chunk: (
                    sb.table("versions").select("id, item_id").in_("item_id", _c).order("id")
                    .range(off, off + lim - 1))):
                bid = batch_of.get(str(v.get("item_id")))
                if bid in out and v.get("id"):
                    out[bid].append(str(v["id"]))
    except Exception as exc:                            # noqa: BLE001
        logger.warning("lesson exposure report: items / versions unreadable: %s", f"{type(exc).__name__}: {exc}"[:200])
        return None
    return out


def _maybe_eq(q, col: str, value):
    return q.eq(col, value) if value else q


def insert_commit_metrics(sb, *, project_id: str, user_id: str, phase_ms: dict,
                          counters: dict, meta: dict) -> str | None:
    """一次 commit_drafts 的耗时与判定结局, 落一行 ``batch_metrics``。

    为什么是这张表、不新加迁移: 它本来就是「每批一行的指标快照」(phase_ms / counters /
    meta 三个 jsonb), 历史页就是从它查"哪一批慢"。一次 commit 就是一次交付, 同一个形状。
    用 ``meta.mode = 'deskcore_commit'`` 与 Streamlit 生成那两种(queue / quick)分开。

    ⚠️ ``batch_id`` 刻意留 NULL(本次建出的 batch 记在 ``meta.batch_id``): 历史页按
    batch_id 把指标挂到批次上, 挂上去会给写作台的批次显示一块 setup/llm/db_save 全是 0
    的"性能指标", 那是误导。``batch_id`` 列本来就可空。

    异常原样上抛 —— 调用方(core)自己吞, 并保证它不影响入库结果。

    回插进去那一行的 ``id``(回包里没有就是 None): 改稿的后台规则复查(AU-F07)拿它把结果写回同一行的 meta。
    """
    res = sb.table("batch_metrics").insert({
        "batch_id": None,
        "project_id": project_id,
        "user_id": user_id,
        "phase_ms": phase_ms or {},
        "counters": counters or {},
        "meta": meta or {},
        "injection": {},
    }).execute()
    rows = getattr(res, "data", None) or []
    row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
    return str(row["id"]) if row.get("id") else None


TOOL_CALL_MODE = "tool_call"


def insert_tool_call_metrics(sb, *, project_id: str | None, user_id: str, phase_ms: dict, counters: dict,
                             meta: dict) -> None:
    """一次工具调用的留痕(deskcore/calllog.py, 2026-11-11), 落一行 ``batch_metrics``, ``meta.mode = 'tool_call'``。

    同 ``insert_commit_metrics``: 不加迁移, ``batch_id`` 留 NULL。和存档那一行(``deskcore_commit``)、Streamlit 生成的那两种
    靠 ``meta.mode`` 分开 —— mode 在这里写死, 调用方漏传也不会落一行分不出来的。读这张表的地方都要按 mode 或 batch_id 筛
    (历史页 ``db.list_batch_metrics`` 只读有 batch_id 的行)。
    列的约束(migrations/000_baseline.sql; 2026-11-11 在生产库 information_schema 核过): ``batch_id`` / ``project_id`` 可空,
    ``project_id`` 有外键(调用没成时调用方传 None), ``user_id`` 是非空的 uuid —— 认不出调用者的调用 calllog 不记。
    ``meta`` 里只有数、固定的词和 8 位代号, 没有任何稿子 / 评论 / 规则的文字(calllog.build 保证)。异常原样上抛, calllog 自己吞。
    """
    sb.table("batch_metrics").insert({
        "batch_id": None,
        "project_id": project_id,
        "user_id": user_id,
        "phase_ms": phase_ms or {},
        "counters": counters or {},
        "meta": {**(meta or {}), "mode": TOOL_CALL_MODE},
        "injection": {},
    }).execute()


def update_commit_metrics_meta(sb, row_id: str, meta: dict) -> None:
    """把一行 ``batch_metrics`` 的 ``meta`` 整个换成传进来的这份(调用方先把原来那份并进来)。只给改稿的后台规则复查
    (AU-F07)用: 这一行是同一次存档刚插的, 别处不会改它, 整列替换不会盖掉谁。异常原样上抛, 调用方自己吞。"""
    sb.table("batch_metrics").update({"meta": meta or {}}).eq("id", row_id).execute()


# ── 查重时记下的底稿(migrations/018, W-38) ─────────────────────────────────────
# status 里查重真下过的判定(同 core.SNAPSHOT_VERDICTS); 另有 gate_error / writer_edit 两种不是判定(2026-11-26, 见 core 那段)
SNAPSHOT_VERDICT_STATUSES = frozenset({"pass", "warn", "reject"})
SNAPSHOT_COLS = ("id, project_id, user_id, check_id, title, body, angle_key, text_fp, status, "
                 "flywheel_arm, flywheel_arm_source, checked_at")


def snapshots_table_missing(exc: Exception) -> bool:
    """018 没跑(``PGRST205`` 点名 draft_snapshots)。只认这张表 —— 别的缺表 / 权限 / 连接错误照旧当故障(同 W-37 的
    tv_long_vanished_note_ids; schema_object_missing 只给 doctor 用)。"""
    return "pgrst205" in str(exc).lower() and "draft_snapshots" in str(exc)


# 022 给 draft_snapshots 加的那一列(2026-11-15): 这次查重的那一场看到了哪几张经验卡、哪几条规律(core.lesson_exposure)。
# 没跑 022 时库里没有它: 写的一方去掉这一列再写一次, 读的一方退回原来那几列 —— 底稿和 tv-sync 都和 022 之前一样。
# 记住「这一列不在」只记 SNAPSHOT_EXPOSURE_RETRY_SEC: 负责人什么时候跑了 022, 最多过这么久就自己用上, 不用重新部署。
SNAPSHOT_EXPOSURE_COL = "lesson_exposure"
SNAPSHOT_EXPOSURE_RETRY_SEC = 600.0
_snapshot_exposure_state = {"missing_until": 0.0, "warned": False}


def snapshot_exposure_column_missing(exc: Exception) -> bool:
    """022 没跑: 写(``PGRST204``)或读(``42703 column … does not exist``)时点名的是 ``lesson_exposure`` 这一列。只认这一列 ——
    别的缺列 / 缺表 / 权限 / 连接错误照旧当故障(同 tv_gate_columns_missing 的纪律)。"""
    msg = str(exc).lower()
    if not ("does not exist" in msg or "42703" in msg or "pgrst204" in msg):
        return False
    return "column" in msg and re.search(rf"(?<![a-z_]){SNAPSHOT_EXPOSURE_COL}(?![a-z_])", msg) is not None


def _snapshot_exposure_known_missing() -> bool:
    return time.monotonic() < _snapshot_exposure_state["missing_until"]


def _note_snapshot_exposure_missing(what: str) -> None:
    _snapshot_exposure_state["missing_until"] = time.monotonic() + SNAPSHOT_EXPOSURE_RETRY_SEC
    if not _snapshot_exposure_state["warned"]:
        _snapshot_exposure_state["warned"] = True
        logger.warning("draft_snapshots 还没有 lesson_exposure 这一列(migrations/022_lesson_exposure.sql 没跑): %s 照 022 "
                       "之前的样子做, 底稿上不记这一场看到了哪几张经验卡。跑了 022 之后自动用上, 不用重新部署。", what)


def insert_draft_snapshots(sb, rows: list[dict]) -> int:
    """一次查重的几篇底稿, 一次 insert。每行带同样的键(PostgREST 批量写按键的并集补 NULL)。异常原样上抛, 调用方吞。

    行里带着 ``lesson_exposure``(022 的那一列)而库里还没有它: 去掉这一列再写一次, 写进去的行和 022 之前一模一样
    (只警告一次)。别的错误照旧上抛。"""
    if not rows:
        return 0
    has = any(SNAPSHOT_EXPOSURE_COL in r for r in rows)
    bare = [{k: v for k, v in r.items() if k != SNAPSHOT_EXPOSURE_COL} for r in rows] if has else rows
    if has and _snapshot_exposure_known_missing():
        rows, has = bare, False
    try:
        sb.table("draft_snapshots").insert(rows).execute()
    except Exception as exc:                            # noqa: BLE001
        if not (has and snapshot_exposure_column_missing(exc)):
            raise
        _note_snapshot_exposure_missing("查重时记底稿")
        sb.table("draft_snapshots").insert(bare).execute()
    return len(rows)


def snapshots_misconfigured(exc: Exception) -> bool:
    """读底稿的错是不是库的配置问题(018 跑了一半: 缺权限 42501 / 缺列 42703 / PGRST204), 不是一时的网络 / 库故障。
    tv-sync 遇到配置问题不扣下补录(扣下会每晚都扣、补录一直停着), 照旧补录、退出码 1 让人去修; 一时的故障才扣一晚。"""
    msg = str(exc).lower()
    return ("permission denied for table" in msg or "42501" in msg or "42703" in msg or "pgrst204" in msg
            or ("column" in msg and "does not exist" in msg))


def pending_draft_snapshots(sb, project_ids: list[str], *, since: str) -> list[dict] | None:
    """这几个写作台项目近来还没转正的底稿(``checked_at >= since``, ``promoted_at`` 为空), 全文。
    018 没跑回 None(调用方跳过底稿那一遍、照旧补录); 别的错误原样上抛, 调用方按 snapshots_misconfigured 分: 配置问题照旧
    补录、退出码 1; 一时的故障那晚不补录(补录是终态, 一次读失败不能把本该对上底稿的帖变成永远的副本)。"""
    def _read(pid: str, cols: str) -> list[dict]:
        return _paged(lambda off, lim: (
            sb.table("draft_snapshots").select(cols)
            .eq("project_id", pid).is_("promoted_at", "null").gte("checked_at", since)
            .order("checked_at").order("id").range(off, off + lim - 1)))

    out: list[dict] = []
    # 022 的那一列(这一场看到了哪几张卡)读得到就一起读, 转正的 batch 把它带过去; 读不到(022 没跑)退回原来那几列
    wide = not _snapshot_exposure_known_missing()
    for pid in sorted({str(p) for p in project_ids if p}):
        try:
            try:
                out += _read(pid, f"{SNAPSHOT_COLS}, {SNAPSHOT_EXPOSURE_COL}" if wide else SNAPSHOT_COLS)
            except Exception as exc:                    # noqa: BLE001
                if not (wide and snapshot_exposure_column_missing(exc)):
                    raise
                _note_snapshot_exposure_missing("tv-sync 读底稿")
                wide = False
                out += _read(pid, SNAPSHOT_COLS)
        except Exception as exc:                        # noqa: BLE001
            if snapshots_table_missing(exc):
                return None
            raise
    if not wide:                                        # 前面几个项目带着那一列读的: 一律去掉, 这一晚按「读不到」算
        out = [{k: v for k, v in r.items() if k != SNAPSHOT_EXPOSURE_COL} for r in out]
    return out


def mark_snapshots_promoted(sb, ids: list[str], *, version_id: str, note_id: str | None) -> int:
    """这几行底稿转正了: 记版本、时刻、第一条对上的笔记。只改还没转正的行(并发 / 重跑不覆盖)。"""
    done = 0
    for chunk in db._in_chunks(list(dict.fromkeys(str(i) for i in ids)), 100):
        res = (sb.table("draft_snapshots")
               .update({"version_id": version_id, "promoted_at": iso_now(), "note_id": note_id})
               .in_("id", chunk).is_("promoted_at", "null").execute())
        done += len(res.data or [])
    return done


def snapshotted_angle_keys(sb, project_id: str, user_id: str | None, days: int) -> dict[str, str]:
    """这个人在这个项目近 ``days`` 天查重时带过、而且最近一次查重没被打回(pass / warn)的 angle_key → 最近一次查重的时刻
    (W-38): 这些牌的稿子已经写出来、查过重了, 发出去以后 tv-sync 会从飞书对回来销账 —— 那次查重之前抽的不算"抽了没写"
    (之后又抽到的照旧算, 见 angle_debt)。最近一次是 reject 的(查重打回、可能没再写)照旧算欠着。读不到(018 没跑 / 任何
    错误)回空: 只是少排除几张, 不能把简报弄坏。只收能安全放进 in_() 查询的形状(_LEDGER_LOOKUP_KEY); 调用方再按发牌的
    形状筛。

    挑「最近一次」只看真下过判定的行(pass / warn / reject, 2026-11-26): 查重出错时记下的(gate_error)、record_edit 的写手
    手改版(writer_edit, 本来就不带 angle_key)不是判定 —— 先通过、重查时查重超时了, 那张牌照旧算写过了, 不因为一次出错
    回到「抽了没写」。只有出错的行、没有判定的那张照旧算欠着。"""
    if not user_id:
        return {}
    try:
        rows = _paged(lambda off, lim: (
            sb.table("draft_snapshots").select("id, angle_key, status, checked_at")
            .eq("project_id", project_id).eq("user_id", user_id)
            .not_.is_("angle_key", "null").gte("checked_at", iso_ago(days))
            .order("id").range(off, off + lim - 1)), hard_cap=5000)
    except Exception:                                   # noqa: BLE001
        logger.warning("read snapshotted angle keys failed (project=%s)", project_id, exc_info=True)
        return {}
    latest: dict[str, tuple[str, str | None]] = {}
    for r in rows:
        k = str(r.get("angle_key") or "")
        at = str(r.get("checked_at") or "")
        if r.get("status") not in SNAPSHOT_VERDICT_STATUSES:
            continue
        if _LEDGER_LOOKUP_KEY.fullmatch(k) and (k not in latest or at >= latest[k][0]):
            latest[k] = (at, r.get("status"))
    return {k: at for k, (at, status) in latest.items() if status in ("pass", "warn")}


BATCH_SUPERSEDE_RPC = "deskcore_supersede_snapshots"


def supersede_snapshots(sb, project_id: str, by_fp: dict[str, str],
                        *, receipts: dict[str, int] | None = None) -> int:
    """存了档的稿子(``{text_fp: version_id}``), 同一个项目里同样文字的底稿记成已转正(W-38 复审): 它已经有版本了, 发出去
    以后主索引对得上; 底稿留着没用, 还可能在那一版不再是 best 之后被另转一份。调用方吞异常。

    多版不同 version_id 时优先走 ``deskcore_supersede_snapshots`` 单趟批量 RPC 并记录逐项回执;
    单版(或仅 1 篇)直接走单条 PostgREST UPDATE; RPC 未部署或中途异常时仅对未完成项回退逐条执行, 不重放已成功项。
    """
    if not by_fp:
        return 0

    done = 0
    done_fps: set[str] = set()
    by_vid: dict[str, list[str]] = {}
    for text_fp, vid in by_fp.items():
        if text_fp and vid:
            by_vid.setdefault(str(vid), []).append(str(text_fp))

    if not by_vid:
        return 0

    if len(by_vid) == 1:
        vid, fps = next(iter(by_vid.items()))
        now_s = iso_now()
        if len(fps) == 1:
            res = (sb.table("draft_snapshots").update({"version_id": vid, "promoted_at": now_s})
                   .eq("project_id", project_id).eq("text_fp", fps[0]).is_("promoted_at", "null").execute())
            cnt = len(res.data or [])
            if receipts is not None:
                receipts[fps[0]] = cnt
            return cnt
        try:
            for chunk in db._in_chunks(fps, 100):
                res = (sb.table("draft_snapshots").update({"version_id": vid, "promoted_at": now_s})
                       .eq("project_id", project_id).in_("text_fp", chunk).is_("promoted_at", "null").execute())
                rows = res.data or []
                done += len(rows)
                if receipts is not None:
                    per_fp: dict[str, int] = {f: 0 for f in chunk}
                    for r in rows:
                        rf = r.get("text_fp") if isinstance(r, dict) else None
                        if rf in per_fp:
                            per_fp[rf] += 1
                    receipts.update(per_fp)
                done_fps.update(chunk)
            return done
        except Exception:
            logger.warning("batch single-version supersede_snapshots failed (project=%s), falling back per-item",
                           project_id, exc_info=True)

    if len(by_vid) >= 2 and hasattr(sb, "rpc"):
        pairs = [{"text_fp": str(tfp), "version_id": str(vid)}
                 for tfp, vid in by_fp.items() if tfp and vid and str(tfp) not in done_fps]
        for start in range(0, len(pairs), 100):
            chunk_pairs = [p for p in pairs[start:start + 100] if p["text_fp"] not in done_fps]
            if not chunk_pairs:
                continue
            try:
                rpc_rows = (sb.rpc(BATCH_SUPERSEDE_RPC, {
                    "_project_id": project_id,
                    "_pairs": chunk_pairs,
                }).execute()).data or []
                for r in rpc_rows:
                    if not isinstance(r, dict):
                        continue
                    tfp = str(r.get("text_fp") or "")
                    if not tfp or tfp in done_fps:
                        continue
                    cnt = int(r.get("updated_count") or 0)
                    done += cnt
                    if receipts is not None:
                        receipts[tfp] = cnt
                    done_fps.add(tfp)
            except Exception as exc:
                if not rpc_missing(exc):
                    logger.warning(
                        "deskcore_supersede_snapshots RPC failed (project=%s), falling back for %d remaining items: %s",
                        project_id, len(by_fp) - len(done_fps), f"{type(exc).__name__}: {exc}"[:200])
                break

    now_s = iso_now()
    for text_fp, vid in by_fp.items():
        s_fp = str(text_fp or "")
        s_vid = str(vid or "")
        if not s_fp or not s_vid or s_fp in done_fps:
            continue
        res = (sb.table("draft_snapshots").update({"version_id": s_vid, "promoted_at": now_s})
               .eq("project_id", project_id).eq("text_fp", s_fp).is_("promoted_at", "null").execute())
        cnt = len(res.data or [])
        done += cnt
        if receipts is not None:
            receipts[s_fp] = cnt
        done_fps.add(s_fp)
    return done


def delete_old_snapshots(sb, *, before: str) -> int:
    """底稿留够天数就删(存的是没发出去的稿子全文, 只留 tv-sync 用得着的那一段)。回删了几行。"""
    res = sb.table("draft_snapshots").delete().lt("checked_at", before).execute()
    return len(res.data or [])


def consume_own_angle(sb, project_id: str, angle_key: str, version_id: str, *, user_id: str | None,
                      drawn_before: str) -> bool:
    """底稿转正时销牌(W-38 复审): 只销写这篇的人自己、在这次查重之前抽的、还没销的那张(最晚的一张), 不像 consume_angle
    那样找不到自己的就销别人的 —— 转正发生在发布之后的某一晚, 那时台账里同一个 key 可能还有队友重抽的、或者他自己后来重抽
    还没写的, 销错了就把真欠着的牌抹掉。找不到就不销, 回 False。"""
    if not user_id or not angle_key:
        return False
    rows = (sb.table("angle_ledger").select("id")
            .eq("project_id", project_id).eq("angle_key", angle_key).eq("drawn_by", user_id)
            .is_("consumed_version_id", "null").lte("drawn_at", drawn_before)
            .order("drawn_at", desc=True).range(0, 0).execute()).data or []
    if not rows:
        return False
    res = (sb.table("angle_ledger").update({"consumed_version_id": version_id, "consumed_at": iso_now()})
           .eq("id", rows[0]["id"]).is_("consumed_version_id", "null").execute())
    return bool(res.data or [])


def fingerprint_keys(sb, project_id: str, version_ids: list[str]) -> dict[str, set[tuple]]:
    """这几版已有的指纹行, 每行按 (开头哈希, 四字串 sketch) 记 —— 底稿转正半途断了, 后面几晚只补还没写的那几行(底稿那一行
    写了、发出去的帖那一行还没有的, 照样补上)。形状同 existing_fingerprint_sketches。"""
    out: dict[str, set[tuple]] = {}
    for chunk in db._in_chunks(list(dict.fromkeys(version_ids)), 100):
        rows = (sb.table("draft_fingerprints").select("version_id, opening_hash, ngram_hashes")
                .eq("project_id", project_id).in_("version_id", chunk).execute()).data or []
        for r in rows:
            if r.get("version_id"):
                out.setdefault(str(r["version_id"]), set()).add(
                    (r.get("opening_hash") or "", tuple(sorted(r.get("ngram_hashes") or []))))
    return out


def fingerprint_meta(sb, project_id: str, version_ids: list[str]) -> dict[str, dict]:
    """这几版已有的指纹行(W-40): ``{version_id: {"pairs", "created_at", "user_id", "angle_key"}}``。``pairs`` 每行一个
    ((开头哈希, 四字串 sketch), 标题原文) —— 正文同 fingerprint_keys, 标题由调用方规范化;
    写手 / angle_key / 时刻取这一版最早那行(底稿或存档时记的那行) —— 帖的文字记在同一版下, 跟着它走。没有指纹行的版本不在里面。"""
    out: dict[str, dict] = {}
    for chunk in db._in_chunks(list(dict.fromkeys(version_ids)), 100):
        rows = (sb.table("draft_fingerprints")
                .select("version_id, title, opening_hash, ngram_hashes, created_at, user_id, angle_key")
                .eq("project_id", project_id).in_("version_id", chunk).execute()).data or []
        for r in sorted(rows, key=lambda r: str(r.get("created_at") or "")):
            if not r.get("version_id"):
                continue
            m = out.setdefault(str(r["version_id"]), {"pairs": set(), "created_at": r.get("created_at"),
                                                       "user_id": r.get("user_id"), "angle_key": r.get("angle_key")})
            m["pairs"].add(((r.get("opening_hash") or "", tuple(sorted(r.get("ngram_hashes") or []))),
                            r.get("title") or ""))
            m["angle_key"] = m["angle_key"] or r.get("angle_key")
    return out


def version_times(sb, version_ids: list[str]) -> dict[str, str]:
    """``{version_id: created_at}``(W-40: 那一版没有指纹行时, 帖的那一行按它自己建的时刻记)。"""
    out: dict[str, str] = {}
    for chunk in db._in_chunks(list(dict.fromkeys(version_ids)), 100):
        for r in (sb.table("versions").select("id, created_at").in_("id", chunk).execute()).data or []:
            if r.get("created_at"):
                out[str(r["id"])] = r["created_at"]
    return out


def draft_snapshots_by_id(sb, project_id: str, user_id: str | None, ids: list[str]) -> dict[str, dict]:
    """按行号取查重时记下的底稿 ``{id: {title, body, angle_key, status, checked_at}}``(score_drafts 只给 draft_id 时用)。只取本项目、
    这位写手自己查重判过 pass / warn 的; 别的一律当没有。"""
    out: dict[str, dict] = {}
    if not user_id:
        return out
    for chunk in db._in_chunks(list(dict.fromkeys(str(i) for i in ids)), 100):
        rows = (sb.table("draft_snapshots").select("id, title, body, angle_key, status, checked_at")
                .eq("project_id", project_id).eq("user_id", user_id).in_("status", ["pass", "warn"])
                .in_("id", chunk).execute()).data or []
        out.update({str(r["id"]): r for r in rows})
    return out


def draft_snapshots_after(sb, project_id: str, user_id: str | None, since: str) -> list[dict]:
    """这位写手在本项目 ``since`` 之后记下的底稿(新的在前), 翻页拉全。fill_drafts_by_id 拿它看某一稿后来有没有又改过:
    截掉一截的话, 后来改过的那一稿正好在截掉的里面, 就会把写手已经不要的旧稿当成最新的存进去。"""
    def _build(off, lim):
        return (sb.table("draft_snapshots").select("id, title, body, angle_key, checked_at")
                .eq("project_id", project_id).eq("user_id", user_id).gt("checked_at", since)
                .order("checked_at", desc=True).order("id").range(off, off + lim - 1))
    return _paged(_build)


def snapshot_states(sb, ids: list[str]) -> dict[str, str | None]:
    """这几行底稿现在转没转正: ``{id: 转到的 version_id}``, 还没转正的是 None, 已经删了的不在里面。"""
    out: dict[str, str | None] = {}
    for chunk in db._in_chunks(list(dict.fromkeys(str(i) for i in ids)), 100):
        rows = (sb.table("draft_snapshots").select("id, promoted_at, version_id")
                .in_("id", chunk).execute()).data or []
        for r in rows:
            out[str(r["id"])] = str(r.get("version_id") or "?") if r.get("promoted_at") else None
    return out


def angle_consumed_by(sb, project_id: str, version_ids: list[str]) -> set[str]:
    """这几版里已经销过牌的(台账上 consumed_version_id 指着它)。"""
    out: set[str] = set()
    for chunk in db._in_chunks(list(dict.fromkeys(version_ids)), 100):
        rows = (sb.table("angle_ledger").select("consumed_version_id")
                .eq("project_id", project_id).in_("consumed_version_id", chunk).execute()).data or []
        out.update(str(r["consumed_version_id"]) for r in rows if r.get("consumed_version_id"))
    return out


def tv_notes(sb, tv_project_id: str, *, since: str | None = None,
             page: int = TV_NOTES_PAGE) -> list[dict]:
    """TV 的笔记, keyset 翻页(PostgREST 的 db-max-rows 对 RPC 同样生效)。"""
    out: list[dict] = []
    after: str | None = None
    while True:
        rows = (sb.rpc("deskcore_tv_notes", {
            "_tv_project_id": tv_project_id, "_since": since,
            "_after": after, "_limit": page}).execute()).data or []
        out.extend(rows)
        if len(rows) < page:
            return out
        after = rows[-1]["note_id"]


def tv_links(sb, tv_project_id: str) -> dict[str, dict]:
    """已有的对照, 按 note_id。"""
    def _build(off, lim):
        return (sb.table("tv_note_links")
                .select("note_id, project_id, version_id, item_id, match_kind, "
                        "score, lag_days, synced_to_tv_at, candidates, tv_text_fp")
                .eq("tv_project_id", tv_project_id)
                .order("note_id").range(off, off + lim - 1))
    return {r["note_id"]: r for r in _paged(_build)}


def tv_link(sb, note_id: str) -> dict | None:
    """一条对照(全部列) —— tv-resolve 用, 人工判定要看它现在是什么。"""
    rows = (sb.table("tv_note_links").select("*").eq("note_id", note_id)
            .limit(1).execute()).data or []
    return rows[0] if rows else None


def tv_links_upsert(sb, rows: list[dict]) -> int:
    if not rows:
        return 0
    n = 0
    for i in range(0, len(rows), 200):
        chunk = rows[i:i + 200]
        sb.table("tv_note_links").upsert(chunk, on_conflict="note_id").execute()
        n += len(chunk)
    return n


# AU-F02b(2026-12, TV D-173 第 7 条): tv-sync 的 recheck_repointed 读 TV 的 audit_log, 挑出改指之前配上的对照。
TV_REPOINT_CHUNK = 100
TV_REPOINT_COLS = "row_id, occurred_at, url:changed_cols->publish_url, acct:changed_cols->account_id"


def tv_repoint_rows(sb, note_ids) -> list[dict] | None:
    """这几篇笔记在 truth_vault.audit_log 里同时改了 publish_url 和 account_id 的 UPDATE 行(TV D-173 第 1 条的前半;
    后半「去掉首尾空白之后前后都不空、不一样」在 tvlink.repoint_times 里判)。

    只取 ``TV_REPOINT_COLS``: 哪篇、什么时候、这两列的前后值 —— 不取别的列的前后值(正文的改动一个字不读)。按
    (schema_name, table_name, row_id) 走 idx_tv_audit_row, 每次 ``TV_REPOINT_CHUNK`` 篇; 两个键在不在由服务端筛
    (同 SQL 的 ``changed_cols ? 'publish_url'``: 键在, 取出来就不是 SQL 的 NULL)。service_role 能 SELECT 这张表。
    读挂了回 None(不抛, 调用方这晚不重对); 日志只记错误, 不记链接。"""
    out: list[dict] = []
    ids = sorted({str(x) for x in note_ids or () if x})
    try:
        for chunk in db._in_chunks(ids, TV_REPOINT_CHUNK):
            def _build(off, lim, chunk=chunk):
                return (sb.schema("truth_vault").table("audit_log").select(TV_REPOINT_COLS)
                        .eq("schema_name", "truth_vault").eq("table_name", "notes").eq("operation", "UPDATE")
                        .in_("row_id", chunk)
                        .not_.is_("changed_cols->publish_url", "null")
                        .not_.is_("changed_cols->account_id", "null")
                        .order("row_id").order("audit_id")
                        .range(off, off + lim - 1))
            out.extend(_paged(_build))
    except Exception as exc:                            # noqa: BLE001
        _tv_warn("tv repoint rows (truth_vault.audit_log)", exc)
        return None
    return out


def tv_links_updated_at(sb, note_ids) -> dict[str, str] | None:
    """这几条对照最后一次写的时刻: ``{note_id: updated_at}``。tv_links 不取这一列(每晚的同步用不着), recheck_repointed
    只为改指过的那几篇读一次。读挂了回 None。"""
    out: dict[str, str] = {}
    ids = sorted({str(x) for x in note_ids or () if x})
    try:
        for chunk in db._in_chunks(ids, TV_REPOINT_CHUNK):
            rows = (sb.table("tv_note_links").select("note_id, updated_at").in_("note_id", chunk)
                    .execute()).data or []
            out.update({str(r["note_id"]): r.get("updated_at") for r in rows if r.get("note_id")})
    except Exception as exc:                            # noqa: BLE001
        _tv_warn("tv links updated_at", exc)
        return None
    return out


class PartialWriteError(RuntimeError):
    """分块写到一半失败。每块各自提交、不回滚, ``done`` 是失败前已经写进去的行数, 调用方照实报(codex review on aw#114)。
    第一块就失败的直接抛原来的错。"""

    def __init__(self, done: int, cause: Exception):
        super().__init__(f"写了 {done} 行之后失败: {type(cause).__name__}: {cause}")
        self.done = done


def tv_links_set_lag(sb, lags: dict[str, int]) -> int:
    """给已有对照补上 lag_days(``{note_id: lag}``), 回实际改到的行数。按 lag 值分组 update, 不走 upsert: 只带两列的
    upsert 会先按插入校验整行的非空约束。"""
    by_lag: dict[int, list[str]] = {}
    for nid, lag in lags.items():
        by_lag.setdefault(int(lag), []).append(nid)
    now, n = iso_now(), 0
    for lag, ids in by_lag.items():
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            try:
                res = (sb.table("tv_note_links").update({"lag_days": lag, "updated_at": now})
                       .in_("note_id", chunk).execute())
            except Exception as exc:                    # noqa: BLE001
                if not n:
                    raise
                raise PartialWriteError(n, exc) from exc
            n += len(res.data or [])
    return n


def tv_links_set_fp(sb, fps: dict[str, str]) -> int:
    """给已有对照记上 TV 正文的指纹(``{note_id: fp}``, W-34), 回实际改到的行数。

    一行一次 update: 每条的值都不一样, 分不了组; 不走 upsert —— 只带两列的 upsert 会先按插入校验整行的非空约束,
    而且一条刚被人在 SQL 编辑器里删掉的对照会被它插回一个残行。不碰 updated_at: 指纹只是"核过了", 对照本身没变。
    上线首晚约 500 行(每条对照第一次记), 之后每晚只有改过字的那几条。"""
    n = 0
    for nid, f in fps.items():
        try:
            res = sb.table("tv_note_links").update({"tv_text_fp": f}).eq("note_id", nid).execute()
        except Exception as exc:                        # noqa: BLE001
            if not n:
                raise
            raise PartialWriteError(n, exc) from exc
        n += len(res.data or [])
    return n


# ── 回流闸 v1(migrations/020, 2026-11-12): 每篇已发帖的来源和结论, 记在对照的四列上 ───────────────────────────
# 取值、判法、哪个原因挡哪一路都在 deskcore/postgate.py; 写的是 core._tv_gate(tv-sync 每晚最后一步)。这里只有读写的形状。
# 四列是后加的: 020 没跑时读不到, 所以【不】并进 tv_links() 的列清单(并进去的话 tv-sync 每个项目都读挂, 同 017 那次),
# 单独一次可选的读, 读不到这四列回 None。
TV_GATE_COLS = ("origin", "gate", "gate_reasons", "gate_at")
TV_GATE_CHUNK = 200
TV_GATE_FLAG_COLS = "note_id, publish_time, tier, data_quality_flags"
TV_GATE_FLAG_MAX_PAGES = 20          # 一个 TV 项目的笔记, 一页 PAGE 行; 最大的项目一千来篇
_TV_MISS_KINDS = ("ingested", "unmatched")


def tv_gate_columns_missing(exc: Exception) -> bool:
    """020 没跑: 读(``42703 column … does not exist``)或写(``PGRST204``)时点名的是回流闸那四列之一。只认这四列 ——
    别的缺列 / 缺表 / 权限 / 连接错误照旧当故障(同 snapshots_table_missing 的纪律)。"""
    msg = str(exc).lower()
    if not ("does not exist" in msg or "42703" in msg or "pgrst204" in msg):
        return False
    return "column" in msg and any(re.search(rf"(?<![a-z_]){c}(?![a-z_])", msg) for c in TV_GATE_COLS)


def tv_links_gate(sb, tv_project_id: str) -> dict[str, dict] | None:
    """这个 TV 项目每一行对照的来源和回流闸结论, 按 note_id: ``{note_id: {match_kind, version_id, score, lag_days,
    origin, gate, gate_reasons, gate_at}}``。前四个是定来源要看的对照列(postgate.origin_of), 后四个是 020 加的。
    020 没跑(读不到那四列)回 None —— 调用方当「没有结论」, 照没有闸时的口径; 别的错误原样上抛。"""
    def _build(off, lim):
        return (sb.table("tv_note_links")
                .select("note_id, match_kind, version_id, score, lag_days, origin, gate, gate_reasons, gate_at")
                .eq("tv_project_id", tv_project_id)
                .order("note_id").range(off, off + lim - 1))
    try:
        return {r["note_id"]: r for r in _paged(_build)}
    except Exception as exc:                            # noqa: BLE001
        if tv_gate_columns_missing(exc):
            return None
        raise


def tv_note_gate_flags(sb, tv_project_id: str) -> list[dict] | None:
    """这个 TV 项目每篇笔记的发布时间、tier、数据质量标记(``TV_GATE_FLAG_COLS``) —— 回流闸判结论用, 不取标题和正文。
    按 note_id 游标翻; 读挂了回 None(同这一组读 truth_vault 的纪律: 不抛, 调用方这晚不判)。"""
    def fetch(after):
        try:
            q = (sb.schema("truth_vault").table("notes").select(TV_GATE_FLAG_COLS).eq("project_id", tv_project_id))
            if after:
                q = q.gt("note_id", after)
            return list(q.order("note_id").limit(PAGE).execute().data or [])
        except Exception as exc:                        # noqa: BLE001
            _tv_warn("tv note gate flags", exc)
            return None
    return _keyset(fetch, max_pages=TV_GATE_FLAG_MAX_PAGES, what="tv note gate flags")


def tv_links_set_gate(sb, groups: list[tuple[str, str, dict, list[str]]], *, at: str, stop=None) -> int:
    """把结论写到对照上, 回实际改到的行数。``groups`` 每组 ``(origin, gate, gate_reasons, [note_id…])``: 值一样的行
    一次 update(同 tv_links_set_lag 的形状), 一次最多 TV_GATE_CHUNK 行。

    只带回流闸那四列(负载在这里拼, 调用方递不进别的列): 对照本身的列 —— match_kind / version_id / score / candidates /
    updated_at —— 一个不碰, 补录的、人定过的对照照旧钉着。不走 upsert: 只带几列的 upsert 会先按插入校验整行的非空约束,
    而且一条刚被人删掉的对照会被它插回一个残行。``stop()`` 回真就不再发下一块(时间用完了, 剩下的明晚再判)。"""
    n = 0
    for origin, gate, reasons, ids in groups:
        payload = {"origin": origin, "gate": gate, "gate_reasons": reasons, "gate_at": at}
        for i in range(0, len(ids), TV_GATE_CHUNK):
            if stop is not None and stop():
                return n
            try:
                res = sb.table("tv_note_links").update(payload).in_("note_id", ids[i:i + TV_GATE_CHUNK]).execute()
            except Exception as exc:                    # noqa: BLE001
                if not n:
                    raise
                raise PartialWriteError(n, exc) from exc
            n += len(res.data or [])
    return n


def tv_links_touch_gate(sb, note_ids: list[str], *, at: str, stop=None) -> int:
    """结论没变的行只刷新 gate_at(「这一晚判过它」), 回实际改到的行数。只带这一列; 分块、``stop`` 同 tv_links_set_gate。"""
    n = 0
    for i in range(0, len(note_ids), TV_GATE_CHUNK):
        if stop is not None and stop():
            return n
        try:
            res = (sb.table("tv_note_links").update({"gate_at": at})
                   .in_("note_id", note_ids[i:i + TV_GATE_CHUNK]).execute())
        except Exception as exc:                        # noqa: BLE001
            if not n:
                raise
            raise PartialWriteError(n, exc) from exc
        n += len(res.data or [])
    return n


def tv_links_set_score(sb, scores: dict[str, float]) -> int:
    """给对不上的对照(ingested / unmatched)补上 score(``{note_id: 包含度}``), 回实际改到的行数。

    只带 score 一列, 按值分组 update(绝大多数是 0.0, 一组)。过滤里再钉两条, 调用方算错了也写不坏:
    只改 match_kind 是对不上的那两种、而且 score 还是空的行 —— 对上了的对照的分数、已经记过的分数都改不到。
    不碰 updated_at / match_kind / version_id: 补录的对照是终态, 这里只是补一个读数。"""
    by_score: dict[float, list[str]] = {}
    for nid, s in scores.items():
        by_score.setdefault(round(float(s), 3), []).append(nid)
    n = 0
    for score, ids in by_score.items():
        for i in range(0, len(ids), TV_GATE_CHUNK):
            try:
                res = (sb.table("tv_note_links").update({"score": score})
                       .in_("note_id", ids[i:i + TV_GATE_CHUNK])
                       .in_("match_kind", list(_TV_MISS_KINDS)).is_("score", "null").execute())
            except Exception as exc:                    # noqa: BLE001
                if not n:
                    raise
                raise PartialWriteError(n, exc) from exc
            n += len(res.data or [])
    return n


# ── 回流闸读的一方: 写作台「学」的那一路(A4, 2026-11-12; docs/deskcore.md §3.30) ────────────────────────────────
# 两处读: 简报的 working 标题(_recent_published)、发牌的起量帖参照(priors.fetch_project → _hit_pool)。都只问「这几篇里
# 哪些被挡着」, 按 note_id 读 gate / gate_reasons 两格, 判法是 postgate.blocked(..., BLOCKS_DESK) —— 按原因判, 不按结论判。
# 开关 config.RETURN_GATE_ENFORCE(2026-11-16 起默认开)在调用的那一刻读。三种情形一律「不筛」, 和没有闸时一字不差:
#   · 开关关着: 一个请求都不发;
#   · 020 没跑(读不到那几列);
#   · 读挂了(记 WARN)。
# 没有对照行的帖、判过之前的帖也不在「挡着」里: 没有结论 = 照没有闸时的口径。
TV_GATE_READ_CHUNK = 100


def return_gate_on() -> bool:
    """回流闸读的一方开没开(config.RETURN_GATE_ENFORCE; 每次现读, 测试 monkeypatch 得到)。"""
    import config
    return bool(getattr(config, "RETURN_GATE_ENFORCE", False))


def tv_gate_blocked_note_ids(sb, note_ids, *, blocking=None) -> set[str] | None:
    """这几篇里回流闸判过、没放行、原因挡着这一路的 note_id(``blocking`` 默认写作台那一路 postgate.BLOCKS_DESK)。
    只取 note_id / gate / gate_reasons 三列, 一次问 TV_GATE_READ_CHUNK 篇。020 没跑(读不到那几列)回 None;
    别的错误原样上抛。不看开关 —— 要「关着就不读、读不到就不筛」的用 desk_gate_blocked。"""
    from . import postgate                              # 晚 import: postgate 带着 priors, 同 _is_working
    blocking = postgate.BLOCKS_DESK if blocking is None else blocking
    ids = sorted({str(i) for i in note_ids or () if i})
    out: set[str] = set()
    for i in range(0, len(ids), TV_GATE_READ_CHUNK):
        try:
            rows = (sb.table("tv_note_links").select("note_id, gate, gate_reasons")
                    .in_("note_id", ids[i:i + TV_GATE_READ_CHUNK]).execute()).data or []
        except Exception as exc:                        # noqa: BLE001
            if tv_gate_columns_missing(exc):
                return None
            raise
        out.update(str(r["note_id"]) for r in rows if r.get("note_id") and postgate.blocked(r, blocking))
    return out


def desk_gate_blocked(sb, note_ids, *, what: str = "desk") -> frozenset:
    """写作台「学」的那一路在这几篇里不能用的(见上面那段)。**不抛**; 开关关着、020 没跑、读挂了都回空(= 不筛)。"""
    try:
        if not return_gate_on():
            return frozenset()
        ids = [i for i in note_ids or () if i]
        if not ids:
            return frozenset()
        got = tv_gate_blocked_note_ids(sb, ids)
    except Exception as exc:                            # noqa: BLE001 — 增强项, 读不到就照没有闸时的口径
        logger.warning("%s: return gate verdicts unreadable (%s); nothing is filtered this time", what,
                       f"{type(exc).__name__}: {exc}"[:200])
        return frozenset()
    if got is None:
        logger.info("%s: migration 020 not applied (no gate columns on tv_note_links); nothing is filtered", what)
        return frozenset()
    return frozenset(got)


def tv_edit_diffs_demote(sb, note_ids: list[str]) -> int:
    """这些笔记的差异行降回 diff_rev 0, 回实际改到的行数: 对照现在不该算差异了(重对到抄回的那版 / 补上的 lag < 0),
    摘要不再读它。"""
    n = 0
    for i in range(0, len(note_ids), 200):
        chunk = list(note_ids[i:i + 200])
        try:
            res = sb.table("tv_edit_diffs").update({"diff_rev": 0}).in_("note_id", chunk).execute()
        except Exception as exc:                        # noqa: BLE001
            if not n:
                raise
            raise PartialWriteError(n, exc) from exc
        n += len(res.data or [])
    return n


def tv_backfill_lineage(sb, links: list[dict]) -> int:
    """把对照写回 TV 的 source_autowriter_* 两列(只填 NULL 的行), 回实际更新数。"""
    if not links:
        return 0
    res = sb.rpc("deskcore_tv_backfill_lineage", {"_links": [
        {"note_id": l["note_id"], "version_id": l["version_id"], "item_id": l.get("item_id")}
        for l in links if l.get("version_id")]}).execute()
    data = res.data
    if isinstance(data, list):
        data = data[0] if data else 0
    return int(data or 0)


def tv_links_mark_unsynced(sb, note_ids: list[str]) -> None:
    """这几条对照标成"现在这一版还没回填进 TV"(synced_to_tv_at = NULL), W-34 撤回 TV 旧血缘之前先标(见 core.tv_sync)。"""
    for i in range(0, len(note_ids), 200):
        (sb.table("tv_note_links").update({"synced_to_tv_at": None})
         .in_("note_id", note_ids[i:i + 200]).execute())


def tv_clear_lineage(sb, links: list[dict]) -> set[str]:
    """撤回写作台自己写进 TV 的血缘(W-34, migrations/017): TV 的 source_autowriter_version_id / _item_id 两列都还
    等于传进来的 (version_id, item_id) 才清成 NULL。回实际清了的 note_id —— 没清掉的(TV 里已经是别的值)调用方不挪。
    不吞异常: 清没清成决定对照挪不挪, 调用方要知道。"""
    rows = [{"note_id": l["note_id"], "version_id": l["version_id"], "item_id": l.get("item_id")}
            for l in links if l.get("version_id")]
    if not rows:
        return set()
    data = sb.rpc("deskcore_tv_clear_lineage", {"_links": rows}).execute().data
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], list):
        data = data[0]                                  # 有的客户端把标量 JSONB 再包一层
    return {str(x) for x in (data or [])}


def tv_mark_synced(sb, note_ids: list[str]) -> None:
    for i in range(0, len(note_ids), 200):
        (sb.table("tv_note_links").update({"synced_to_tv_at": iso_now()})
         .in_("note_id", note_ids[i:i + 200]).execute())


# ── comments_for: 按发布链接找 TV 的帖子和它已有的评论(2026-10-19, D-120) ─────────────────────
# 与 tv_project_categories 同一种读法(service_role 直读 truth_vault, 前提见那里的说明)。这两个**不吞异常**:
# 读不到时 core 要如实说"这次没查成", 不能说成"TV 里没有这条"(那会让写手去贴正文, 而问题其实在服务端)。
TV_LINK_PAGE = 50
TV_LINK_SCAN_MAX = 400
TV_COMMENTS_MAX = 100


def _like_escape(s: str) -> str:
    """LIKE 的通配符照字面: ``_`` 在 like 里是任意一个字符(抖音短链 id 里就有)。"""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def tv_notes_by_link_token(sb, token: str, *, accept=None) -> list[dict]:
    """publish_url 里含 ``token`` 的笔记, 新发布的在前。token 只含字母数字 _ -。

    ``accept(row)`` 是调用方的精确比对(tvlink.link_key): 粗筛是 ilike(不分大小写), 一页里可能全是"包含这一段"
    却不是这条链接的; 一页页往下翻, 直到有精确命中的那一页(最多翻 TV_LINK_SCAN_MAX 行)。只截一页的话, 真的那条
    可能被挤到截断之外, 报成"TV 里没有"(codex review on aw#107)。"""
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]{4,32}", token):
        return []
    pattern = f"%{_like_escape(token)}%"
    for off in range(0, TV_LINK_SCAN_MAX, TV_LINK_PAGE):
        rows = (sb.schema("truth_vault").table("notes")
                .select("note_id, project_id, title, body, raw_content, publish_url, publish_time, "
                        "comments_count, tier")
                .ilike("publish_url", pattern)
                .order("publish_time", desc=True).order("note_id")
                .range(off, off + TV_LINK_PAGE - 1).execute()).data or []
        hits = [r for r in rows if accept is None or accept(r)]
        if hits or len(rows) < TV_LINK_PAGE:
            return hits
    return []


# ── comments_for: 没有链接时按贴来的正文找帖(2026-11-02) ───────────────────────────────────────────
# 粗筛用正文里一段连续的汉字 / 字母 / 数字(core._text_probe 挑): 只许这几类字符, 进 PostgREST 的过滤串里没有 % _ , ( )
# 空格这些语法字符; 照样过一遍 _like_escape(这个字符集下不起作用, 防的是以后有人放宽字符集)。只比 raw_content:
# 11-02 查生产库 truth_vault.notes 6838 行, body 列一行都没有值、raw_content 每行都有(「【标题】… 【正文】…」或整段),
# 标题列有值的 130 行。一页 30 条: 同一天抽查五个项目 1489 篇, 每篇正文里最长的那段(截 16 字)在本项目里最多出现在
# 27 篇里(94% 只有它自己), 一页就装得下; 装不下的(共用的品牌话术)由调用方换一段再查一次。不吞异常, 由 core 决定怎么退。
TV_TEXT_PAGE = 30
TV_TEXT_RUN_CHARS = "0-9A-Za-z\u3400-\u4dbf\u4e00-\u9fff"      # 数字、ASCII 字母、汉字(基本区 + 扩展 A)
TV_TEXT_RUN_MIN, TV_TEXT_RUN_MAX = 8, 16
_TV_TEXT_RUN_RE = re.compile(f"[{TV_TEXT_RUN_CHARS}]{{{TV_TEXT_RUN_MIN},{TV_TEXT_RUN_MAX}}}")


def tv_notes_by_text_run(sb, run: str, tv_project_ids: list[str], *, page: int = TV_TEXT_PAGE) -> list[dict]:
    """这几个 TV 项目里 raw_content 含 ``run`` 的笔记, 新发布的在前, 只取一页(``page`` 条)。

    ``run`` 只许汉字 / 字母 / 数字、8~16 个, 别的一律不查、回 ``[]``。这只是粗筛(ilike 不分大小写, 一段话也可能
    几篇共用), 是不是同一篇由调用方按全文再比。项目号来自 ``tv_project_map``, 不是用户给的字。"""
    ids = [str(i) for i in (tv_project_ids or []) if i]
    if not ids or not isinstance(run, str) or not _TV_TEXT_RUN_RE.fullmatch(run):
        return []
    return list((sb.schema("truth_vault").table("notes")
                 .select("note_id, project_id, title, body, raw_content, publish_url, publish_time, "
                         "comments_count, tier")
                 .in_("project_id", ids)
                 .ilike("raw_content", f"%{_like_escape(run)}%")
                 .order("publish_time", desc=True).order("note_id")
                 .range(0, page - 1).execute()).data or [])


def tv_vanished_note_ids(sb, note_ids: list[str]) -> set[str]:
    """这几条里哪些在 TV 的 ``truth_vault.v_notes_vanished``: 飞书里删了、或挪去别的表, TV 那一行还留着(D-103)。

    给 core._note_from_link 用: 运营把帖子挪表之后, 同一条链接在 TV 里会有两行(旧项目已删的那行 + 新项目的那行),
    不能让已删的那行定项目(2026-10-26 BJS_phase1 → BJS_phase2, I-22)。service_role 有这张视图的 SELECT(10-26 核过)。
    不吞异常, 读不到时调用方自己决定怎么退。"""
    ids = sorted({str(i) for i in note_ids if i})
    out: set[str] = set()
    for i in range(0, len(ids), 100):
        rows = (sb.schema("truth_vault").table("v_notes_vanished").select("note_id")
                .in_("note_id", ids[i:i + 100]).execute()).data or []
        out.update(str(r["note_id"]) for r in rows if r.get("note_id"))
    return out


def tv_long_vanished_note_ids(sb, note_ids: list[str], *, min_gap: timedelta) -> set[str]:
    """这几条里, 在 TV 的 ``v_notes_vanished`` 里、而且已经缺席够久的(W-37): 本项目最近一次完整同步的
    ``latest_seen_at`` 比这篇最后被看到的 ``last_seen_at`` 晚至少 ``min_gap``。

    TV 两次完整同步重叠, 或某次同步写库写到一半失败(TV 先在内存里给每篇盖新的 run id, 写失败的那几篇留着旧的), 活着的篇
    也会短暂进视图 —— 一般不到一天, 下一次干净的同步就出来了。飞书里真删了的, 缺口每天变大。
    视图不在(``PGRST205``: 新库 / TV 还没有 D-103)回空: 没有视图时 016 照旧把删了的篇读给 tv-sync, 本来就没有要降的。
    其余错误原样上抛。"""
    ids = sorted({str(i) for i in note_ids if i})
    out: set[str] = set()
    for i in range(0, len(ids), 100):
        try:
            rows = (sb.schema("truth_vault").table("v_notes_vanished")
                    .select("note_id, last_seen_at, latest_seen_at")
                    .in_("note_id", ids[i:i + 100]).execute()).data or []
        except Exception as exc:                        # noqa: BLE001
            if "pgrst205" in str(exc).lower() and "v_notes_vanished" in str(exc):
                return set()
            raise
        for r in rows:
            seen, latest = _ts(r.get("last_seen_at")), _ts(r.get("latest_seen_at"))
            if r.get("note_id") and seen is not None and latest is not None and latest - seen >= min_gap:
                out.add(str(r["note_id"]))
    return out


_TV_COMMENT_SOURCE_MISSING_AT = 0.0     # 上次发现 TV v1.27 没跑(comments 还没有 source 列)的时刻; 10 分钟内不再试
_TV_COMMENT_SOURCE_RETRY_S = 600.0      # 过了再试一次: v1.27 跑完之后不用重启就自己切过去


def _tv_comment_source_missing(exc: Exception) -> bool:
    """TV v1.27 没跑: 读 ``truth_vault.comments`` 时点名的是 ``source`` 这一列不存在。只认这一列, 别的错照常抛。"""
    msg = str(exc).lower()
    return "source" in msg and ("does not exist" in msg or "42703" in msg)


def tv_note_comments(sb, note_id: str, limit: int = TV_COMMENTS_MAX) -> list[dict]:
    """这条笔记在 TV 里**运营写的**评论, 按评论顺序。

    TV v1.27 起 ``comments`` 里多了巡检工具抓的读者评论(``source`` 非空); 那些不是我们布的评论,
    不该进「已有评论」和查重(W-59)。所以只读 ``source`` 为空的行; v1.27 没跑(没有这一列)时照旧全读 ——
    那时表里本来也只有运营写的。"""
    global _TV_COMMENT_SOURCE_MISSING_AT

    def _q(only_operator: bool):
        q = (sb.schema("truth_vault").table("comments")
             .select("comment_id, parent_comment_id, comment_order, comment_role, content, is_pinned")
             .eq("note_id", note_id))
        if only_operator:
            q = q.is_("source", "null")
        return q.order("comment_order").limit(limit)

    if time.monotonic() - _TV_COMMENT_SOURCE_MISSING_AT >= _TV_COMMENT_SOURCE_RETRY_S or not _TV_COMMENT_SOURCE_MISSING_AT:
        try:
            return list(_q(True).execute().data or [])
        except Exception as exc:  # noqa: BLE001 —— 只吞「没有 source 列」, 别的照抛
            if not _tv_comment_source_missing(exc):
                raise
            _TV_COMMENT_SOURCE_MISSING_AT = time.monotonic()
    return list(_q(False).execute().data or [])


# comments_for 末尾那一句读者数(W-62 ③, deskcore/readernums.py)读的评论。和上面的 tv_note_comments(已有评论、查重, W-59)
# 完全分开: 这里读回来的字只给 readernums 算形状, 不进 existing_comments、不进查重。
TV_READER_SOURCE = "linkcheck_records"      # 读者那一侧只认巡检的明细行(D-155)
TV_COMMENT_TEXT_CHUNK = 100


def tv_project_note_ids(sb, tv_project_id: str) -> list[str]:
    """这个 TV 项目的笔记 id(按项目翻页读, 去重、保持顺序)。给 tv_comment_texts 用; **不吞异常**。"""
    tv = str(tv_project_id or "")
    if not tv:
        return []
    return list(dict.fromkeys(str(r["note_id"]) for r in _paged(lambda off, lim: (
        sb.schema("truth_vault").table("notes").select("note_id")
          .eq("project_id", tv).order("note_id").range(off, off + lim - 1))) if r.get("note_id")))


def tv_comment_texts(sb, tv_project_id: str, *, reader: bool, cap: int, note_ids: list[str] | None = None) -> list[str]:
    """这个 TV 项目帖子下的评论原文, 只给 readernums 算形状: ``reader=True`` 读者写的(``source = 'linkcheck_records'``、
    ``is_scripted`` 不是真、``is_truncated`` 不是真、不是贴主), ``reader=False`` 我们铺的(``source`` 为空、不是贴主)。

    先按项目翻页读笔记 id(``tv_project_note_ids``; 调用方已经读过就从 ``note_ids`` 传进来, 读者和我们铺的两种共用一份,
    不重读), 再按 100 个一批 ``in_("note_id", …)`` 翻页读评论(同本文件别处读 truth_vault 的办法, 不用嵌入查询)。服务端
    只按 ``source`` 筛; 只取 content / is_scripted / comment_role / is_truncated 四列, 其余在这里筛。
    ``cap``: 读回来的评论行最多这么多(两种各算各的)。

    **不吞异常**: 没有 ``source`` 这一列(TV v1.27 没跑)时照样报错, 不退回不筛 source 的读法 —— 那样读者和我们铺的就
    混在一起了。调用方(readernums.build)自己兜住、只记异常类型。"""
    tv = str(tv_project_id or "")
    cap = max(int(cap), 0)
    if not tv or not cap:
        return []
    if note_ids is None:
        note_ids = tv_project_note_ids(sb, tv)
    out: list[str] = []
    taken = 0
    for chunk in db._in_chunks(list(dict.fromkeys(note_ids)), TV_COMMENT_TEXT_CHUNK):
        if taken >= cap:
            break

        def _q(off, lim, chunk=chunk):
            q = (sb.schema("truth_vault").table("comments")
                 .select("content, is_scripted, comment_role, is_truncated")
                 .in_("note_id", chunk))
            q = q.eq("source", TV_READER_SOURCE) if reader else q.is_("source", "null")
            return q.order("comment_id").range(off, off + lim - 1)

        rows = _paged(_q, hard_cap=cap - taken)
        taken += len(rows)
        for r in rows:
            text = r.get("content")
            if not isinstance(text, str) or not text.strip() or r.get("comment_role") == "贴主":
                continue
            if reader and (r.get("is_scripted") is True or r.get("is_truncated") is True):
                continue
            out.append(text)
    return out


def tv_note_extra_text(sb, note_id: str, key: str) -> str:
    """这条笔记 ``raw_extra`` 里 ``key`` 那一格的原文; 没有这一格回 ``""``(2026-11-10)。

    飞书里声明过的列在 raw_extra 顶层, 没声明的在 ``_undeclared`` 下 —— 两处都看, 同 TV 同步脚本读维护评论那一格的办法。
    列名由调用方从项目配置里给, 这里不写死。不吞异常: 读不到时调用方自己决定怎么退。"""
    rows = (sb.schema("truth_vault").table("notes").select("raw_extra")
            .eq("note_id", note_id).limit(1).execute()).data or []
    extra = (rows[0] or {}).get("raw_extra") if rows else None
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except (TypeError, ValueError):
            return ""
    if not isinstance(extra, dict) or not key:
        return ""
    val = extra.get(key)
    if val in (None, "") and isinstance(extra.get("_undeclared"), dict):
        val = extra["_undeclared"].get(key)
    if isinstance(val, list):                       # 飞书富文本: 一段段的 {"text": ...}
        val = "".join(v.get("text", "") if isinstance(v, dict) else str(v) for v in val)
    return val if isinstance(val, str) else ""


def tv_targets_of(sb, tv_project_id: str) -> list[dict]:
    """这个 TV 项目对着哪几个写作台项目(``tv_project_map`` 反查)。"""
    return list((sb.table("tv_project_map")
                 .select("tv_project_id, project_id, ingest_target")
                 .eq("tv_project_id", tv_project_id).execute()).data or [])


# ── 人在发布前改了什么(migrations/013, D-120 / W-23) ──────────────────────────────────────────
def tv_edit_diff_revs(sb, tv_project_id: str) -> dict[str, dict]:
    """这个 TV 项目已经算过差异的笔记 → ``{"rev": 按哪一版口径算的(tvlink.DIFF_REV), "version_id": 拿哪一版算的}``。
    夜跑给新对上的、以前漏算的、口径过时的、和对照已经换了版的补算。"""
    def _build(off, lim):
        return (sb.table("tv_edit_diffs").select("note_id, diff_rev, version_id")
                .eq("tv_project_id", tv_project_id).order("note_id").range(off, off + lim - 1))
    return {r["note_id"]: {"rev": int(r.get("diff_rev") or 0), "version_id": r.get("version_id")}
            for r in _paged(_build)}


def tv_edit_diffs_upsert(sb, rows: list[dict]) -> int:
    """按"带了哪些列"分组再分块写。⚠️ 同一次批量 upsert 里各行带的列不一样时, PostgREST 按所有行的键的并集写、
    没带的补 NULL(postgrest-py default_to_null) —— 同一版重算的行故意不带 computed_at(见 core._diff_stamp), 和新算的
    (带)混在一块, 整块撞 computed_at NOT NULL(2026-10-20 生产 tv-sync, BJS / SPX 两个项目的差异一条没写成)。"""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault(tuple(sorted(r)), []).append(r)
    n = 0
    for group in groups.values():
        for i in range(0, len(group), 200):
            chunk = group[i:i + 200]
            try:
                sb.table("tv_edit_diffs").upsert(chunk, on_conflict="note_id").execute()
            except Exception as exc:                    # noqa: BLE001
                if not n:
                    raise
                raise PartialWriteError(n, exc) from exc
            n += len(chunk)
    return n


EDIT_DIGEST_ROWS = 200
_EDIT_DIFF_COLS = ("note_id, match_kind, changed, title_changed, draft_title, published_title, draft_chars, "
                   "published_chars, removed_count, added_count, edited_count, removed_sentences, added_sentences, "
                   "edited_sentences, brand_draft, brand_published, publish_time, computed_at")


def _ts(v) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def tv_edit_diffs_since(sb, project_id: str, since: str | None, *, min_rev: int = 0,
                        limit: int = EDIT_DIGEST_ROWS) -> dict:
    """这个写作台项目 ``since`` 之后算出来的差异: ``{"rows": 改过的那些(旧的在前), "pairs": 全部对数, "more": 还有没有}``。
    按写作台项目读, 不分 TV 项目: 这个项目挂在几个 TV 项目下(BJS-藻油同时在 BJS_phase1 / BJS_phase2 下), 几边的都读到(W-39)。

    只取 ``changed`` 的、**从旧往新**取, 最多 ``limit`` 行(codex review on aw#107): 摘要的 through 就是取到的最后
    一行, 看完之后从那儿接着往后 —— 新的在前取的话, 一次超过 limit 行时更早那些会被 through 一下跨过去、再也
    进不了摘要; 只取改过的, 没改的再多也挡不住后面改过的。截到 limit 时, 最后一个时间点上的行可能没取全
    (同一批 upsert 的 computed_at 可以相同), 那个时间点整体留到下一次。``min_rev``: 口径过时、还没重算的行不读。"""
    def _build(off, lim):
        q = (sb.table("tv_edit_diffs").select(_EDIT_DIFF_COLS).eq("project_id", project_id).eq("changed", True)
             .gte("diff_rev", min_rev))
        if since:
            q = q.gt("computed_at", since)
        return q.order("computed_at").order("note_id").range(off, off + lim - 1)
    rows = _paged(_build, hard_cap=limit + 1)
    more = len(rows) > limit
    if more:
        # 按时间比, 不按字符串: PostgREST 回的小数秒位数不固定
        cut = _ts(rows[limit].get("computed_at"))
        kept = [r for r in rows[:limit] if cut is None or (_ts(r.get("computed_at")) or cut) < cut]
        rows = kept or rows[:limit]       # 全是同一个时间点(不该有): 只能先看这些
    q = (sb.table("tv_edit_diffs").select("note_id", count="exact").eq("project_id", project_id)
         .gte("diff_rev", min_rev))
    if since:
        q = q.gt("computed_at", since)
    resp = q.limit(1).execute()
    pairs = resp.count if isinstance(getattr(resp, "count", None), int) else len(rows)
    return {"rows": rows, "pairs": pairs, "more": more}


# 按人分开看的那一份(docs/deskcore.md §3.68): 只取这位写手自己名下的稿子(差异 → 版本 → item 的 user_id)。
# 分团队 / 个人两层(12-09)以前的稿子都挂在团队的编号下面, 所以不会算到哪一个人头上。
OWN_EDIT_ROWS = 60
_OWN_EDIT_COLS = ("note_id, version_id, title_changed, draft_title, published_title, removed_sentences, added_sentences, "
                  "edited_sentences, computed_at")


def own_edit_diffs(sb, project_id: str, user_id: str, since: str | None, *, min_rev: int = 0,
                   limit: int = OWN_EDIT_ROWS) -> list[dict]:
    """这位写手在这个项目里、``since`` 之后算出来的「发布前改过」的稿子, 旧的在前, 最多 ``limit`` 篇。

    同一版稿子挂在两个 TV 项目下会有两行, 都给(水位要跨过两行); 去重由调用方按 ``version_id`` 做。
    读库出错抛 StyleEditsReadError, 不冒充「没有改过」。"""
    try:
        q = (sb.table("tv_edit_diffs")
             .select(_OWN_EDIT_COLS + ", versions!inner(items!inner(user_id))")
             .eq("project_id", project_id).eq("changed", True).gte("diff_rev", min_rev)
             .eq("versions.items.user_id", user_id))
        if since:
            q = q.gt("computed_at", since)
        rows = q.order("computed_at").order("note_id").limit(int(limit)).execute().data or []
    except Exception as exc:
        logger.exception("read own edit diffs failed")
        raise StyleEditsReadError("这次没读到发布前改过的稿子, 所以没有生成蒸馏任务; 稍后再调 my_style") from exc
    return [{k: v for k, v in r.items() if k != "versions"} for r in rows]


def style_edit_titles(sb, project_id: str, user_id: str, edit_ids: list[str]) -> dict[str, str]:
    """这几对精修的标题(手改版的, 没有就 AI 那版的): 标「出自哪几篇」用。读不到回空, 只是少标来源。"""
    if not edit_ids:
        return {}
    try:
        rows = (sb.table("style_edits").select("id, my_title, ai_title")
                .eq("project_id", project_id).eq("user_id", user_id).in_("id", list(edit_ids)).execute()).data or []
    except Exception as exc:                            # noqa: BLE001
        logger.warning("read style edit titles failed (%s)", type(exc).__name__)
        return {}
    return {str(r["id"]): (r.get("my_title") or r.get("ai_title") or "").strip() for r in rows if r.get("id")}


def tv_edit_diff_at(sb, project_id: str, at: datetime) -> bool:
    """这个项目有没有一行差异的 computed_at 正好是 ``at``: 摘要的 through 就是这样一行的时间, ack 只认它(2026-10-30 复审)。
    之后 tv-sync 又加了新行不影响 —— 那一行还在, 同一版重算也不推它的 computed_at。按时间比, 不按字符串: PostgREST
    回的小数秒位数不固定。"""
    rows = (sb.table("tv_edit_diffs").select("computed_at").eq("project_id", project_id)
            .gte("computed_at", at.isoformat()).order("computed_at").limit(1).execute()).data or []
    return bool(rows) and _ts(rows[0].get("computed_at")) == at


def tv_edit_digest_ack(sb, project_id: str) -> dict | None:
    rows = (sb.table("tv_edit_digest_acks").select("*").eq("project_id", project_id)
            .limit(1).execute()).data or []
    return rows[0] if rows else None


def tv_edit_digest_ack_upsert(sb, project_id: str, *, acked_through: str, acked_by: str | None,
                              rules_recorded: int) -> str:
    """记一笔"摘要看到 acked_through 了", 回实际存下的 through。

    水位只往前走(codex review on aw#107): 两个人先后打开同一个项目、晚拿到摘要的先看完, 早拿到的那份(through 更旧)
    后看完时不许把水位拉回去 —— 否则两次 through 之间那段一周后又出来一遍。先按"库里的比我旧"条件更新; 没更新到
    再看是没有这一行(插)还是库里已经更新(只记看过的人和时间, through 不动)。"""
    meta = {"acked_at": iso_now(), "acked_by": acked_by, "rules_recorded": int(rules_recorded)}
    # 第一笔: 没有这一行就插, 有了就不动(ON CONFLICT DO NOTHING) —— 两个人同时第一次看完时不会互相覆盖
    ins = (sb.table("tv_edit_digest_acks").upsert({"project_id": project_id, "acked_through": acked_through, **meta},
                                                  on_conflict="project_id", ignore_duplicates=True)
           .execute()).data or []
    if ins:
        return acked_through
    hit = (sb.table("tv_edit_digest_acks").update({"acked_through": acked_through, **meta})
           .eq("project_id", project_id).lt("acked_through", acked_through).execute()).data or []
    if hit:
        return acked_through
    sb.table("tv_edit_digest_acks").update(meta).eq("project_id", project_id).execute()
    cur = tv_edit_digest_ack(sb, project_id) or {}
    return str(cur.get("acked_through") or acked_through)


def is_ingest_batch(batch: dict | None) -> bool:
    """这个 batch 是不是从 TV 补录进来的副本(``batches.params.source == 'ingest'``)。

    ``params`` 在库里是 jsonb, PostgREST 回 dict; 老行 / 假件可能给字符串, 也认。
    """
    params = (batch or {}).get("params")
    if isinstance(params, str):
        import json
        try:
            params = json.loads(params)
        except ValueError:
            return False
    return isinstance(params, dict) and params.get("source") == "ingest"


def batch_via(batch: dict | None) -> str | None:
    """这个 batch 的 ``params.via``(2026-11-26): "snapshot" = 查重底稿转正的, "record_edit" = 只由 record_edit 记下的写手
    手改版转正的; 存档建的没有这个键。读不出回 None。"""
    via = _as_params((batch or {}).get("params")).get("via")
    return via if isinstance(via, str) else None


# TV 的爆款同步(truth-vault scripts/sync_truth_vault_baokuan_to_autowriter_items.py)建的 item: batches.params.source 是这个,
# 文字是从 TV 的笔记复制进来的, 不是写作台写的稿。它们留在对照用的那份索引里(那是改这里之前就有的样子, 不在这次动);
# 另一版那份(versions_for_linking 的 ``older``)不收: 这种 item 上不是对照用的那一版, 要么也是 TV 的文字, 要么是写作台在 TV 的
# 文字上改的一版 —— 拿它去接帖, 就是把 TV 的文字认成写作台的产出(同补录副本, A-02)。
TV_COPY_SOURCE = "truth_vault_sync"


def _older_linking_rows(item: dict, chosen: dict, versions: list[dict], project_id: str) -> list[dict]:
    """versions_for_linking 的 ``older``(2026-11-26): 这个 item 除了对照用的那一版之外的各版, 行的样子和对照用的那一版的
    一样, created_at 是那一版自己的(没有就用 item 的)。标题正文都空的不要。

    这些是什么: 改稿(replaces_version_id)之前存的那几版; 老的多引擎 item(db.bulk_create_initial_versions)里一个引擎一版,
    是并列的几稿, 不一定更早。对照索引只有 best(没设 best 就是 version_num 最大的), 帖的文字正好是另一版时就对不上。
    tv-sync 拿这些行做第二遍(core._match_with_older, tvlink.match_note_by_item): 只在对照用的那一版对不上时才看, 同一个
    item 的几版先并成一版再比, 不让兄弟版本互相变成分不出。"""
    out: list[dict] = []
    for v in versions:
        if v is chosen or not v.get("id") or v.get("id") == chosen.get("id"):
            continue
        title = (v.get("title") or "").strip()
        body = (v.get("body") or "").strip()
        if not (title or body):
            continue
        out.append({"version_id": v.get("id"), "item_id": item.get("id"),
                    "project_id": project_id, "title": title, "body": body,
                    "created_at": v.get("created_at") or item.get("created_at"),
                    "ai_engine": v.get("ai_engine"), "via": version_via(item, v)})
    return out


def versions_for_linking(sb, project_id: str, limit: int | None = None, *,
                         older: list | None = None) -> list[dict]:
    """项目里每个 item 的定稿版本, 带 created_at / item_id —— 对照要按时间窗判。

    与 ``legacy_version_pages`` 同样只取 best / 最新那一版: 发出去的是它。

    ⚠️ **补录副本不进对照索引**(TV 2026-10-08 审计 A-02)。``ingest_published`` 建出来的
    版本是从 TV 笔记复制来的(``batches.params.source == 'ingest'``), 它只该被它的
    来源笔记以 ``ingested`` 记住。留在索引里的话, 隔天另一条正文相同的 TV 笔记(SPX
    的「父记录继承正文」让同一段正文出现在十几条笔记上; 交叉发、重发也会)会
    ``body_exact`` 命中这个副本 → ``_backfillable`` 放行 → ``--write-tv`` 把
    ``notes.source_autowriter_version_id`` 写成一个"来自 TV"的版本 —— 正是 tv_sync
    docstring 说要排除的因果倒置, 只是绕了一条路。生产库 10-08 查到 31 篇这样的
    血缘(SPX 23 · HATHERINE 7 · LNKT 1), TV 的模型对比视图把它们算成写作台产出。
    ``ingested`` 对照本身仍靠 ``existing`` 跳过, 不依赖这里。

    ``older``(2026-11-26): 给一个 list 就顺手把各 item 别的版本(_older_linking_rows, 补录副本和 TV_COPY_SOURCE 的 item 不收)
    追加进去, 不多查一次库; 回的这份不变。tv-sync 的第二遍用(core._match_with_older)。
    """
    def _build(off, lim):
        return (sb.table("items")
                .select("id, best_version_id, created_at, "
                        "versions(id, title, body, version_num, created_at, ai_engine), "
                        "batches!inner(project_id, params)")
                .eq("batches.project_id", project_id)
                .order("created_at", desc=True)
                .order("id", desc=True)
                .range(off, off + lim - 1))
    out: list[dict] = []
    for item in _paged(_build, hard_cap=limit):
        if is_ingest_batch(item.get("batches")):
            continue
        versions = item.get("versions") or []
        if not versions:
            continue
        best = item.get("best_version_id")
        chosen = next((v for v in versions if v.get("id") == best), None)
        if chosen is None:
            chosen = max(versions, key=lambda v: v.get("version_num") or 0)
        # ``older``(2026-11-26): 给了就把这个 item 别的版本也收进去(_older_linking_rows), 回的这份照旧每个 item 一版
        if older is not None and _as_params((item.get("batches") or {}).get("params")).get("source") != TV_COPY_SOURCE:
            older.extend(_older_linking_rows(item, chosen, versions, project_id))
        title = (chosen.get("title") or "").strip()
        body = (chosen.get("body") or "").strip()
        if not (title or body):
            continue
        # ai_engine: tv-sync 的指纹自愈只看写作台自己的版本(外部评审 11-04 F05, core._heal_fingerprint_gaps)
        out.append({"version_id": chosen.get("id"), "item_id": item.get("id"),
                    "project_id": project_id, "title": title, "body": body,
                    "created_at": chosen.get("created_at") or item.get("created_at"),
                    "ai_engine": chosen.get("ai_engine"),
                    # via: 写手手改版转正的那一版(record_edit), tv-sync 不给它算改稿差异(2026-11-26, core._tv_edit_diffs)
                    "via": version_via(item, chosen)})
    return out


def version_via(item: dict, version: dict) -> str | None:
    """这一版是不是它所在 batch 转正时建的那一版, 是就回那个 batch 的 ``params.via``(2026-11-26)。

    via 是 batch 的, 「这段字是写手自己的」却是那一版的: 转正只建 version_num = 1 的那一版(_mint_entries); 以后同一个
    item 上加的版本(replaces_version_id 改稿, version_num 2 起)是另一回事 —— 不能跟着 batch 记成 record_edit, 不然连着它
    的帖一声不响地没了改稿差异(复审 11-26)。所以只有 version_num 1(读不到当 1)的那一版带 via, 别的回 None。"""
    if (version.get("version_num") or 1) != 1:
        return None
    return batch_via(item.get("batches"))


# ── 最近发出去 / 写过的标题: 简报里给模型"这批要避开什么"(2026-10-20) ─────────────────────────
# 10-20 生产诊断: 写作台的稿子批批长得像, 飞书里大半被人重写。模型是无状态的, 它不知道这个项目上周发了什么、
# 前天写了什么, 只能在同一份简报里一遍遍写出同一种标题、同一个人设。所以开项目时把标题(只要标题, 不带正文)
# 摆出来让它避开。读法和 desk_gap 同一条纪律: truth_vault.notes 只取 note_id / publish_time 两列, 窗口按发布时间切。
RECENT_TITLE_CHARS = 40
# 先取本项目最近对上的这么多条对照(按 matched_at), 再按 id 查它们的发布时间、按发布时间切窗口。
# ⚠️ 不按"TV 项目最新的笔记一页页往下翻"(codex review on aw#112): 一个 TV 项目对着好几个方向(WTG 15 个)、
# 这个方向对上得少时, 那样要翻满 5 页、每页再查两次对照, 十几次往返全压在 open_project 上。现在固定几次往返。
RECENT_LINKS_SCAN = 400
RECENT_NOTES_CHUNK = 200
RECENT_BATCHES_MAX = 200
RECENT_DRAFT_ITEMS_MAX = 300
# 对上了、有版本的几种; ambiguous / unmatched 没有版本, 不知道是哪一篇, 不算
_RECENT_LINK_KINDS = frozenset({"body_exact", "title_exact", "fuzzy", "edited", "ingested", "tv_lineage"})


def _clean_title(t) -> str:
    return re.sub(r"\s+", " ", str(t or "")).strip()[:RECENT_TITLE_CHARS]


def _title_key(t: str) -> str:
    """去重键: 去掉空白 / 标点 / 表情, 英文不分大小写。"""
    return re.sub(r"[\W_]+", "", t.lower())


# 「working」一栏(angle cards v2 §3.5): 发出去的里面, 发出三天以上、评论 ≥20 或标了爆的几条 —— 给模型学句式和开头的路数。
# 和 priors 的起量口径同一把尺(发出三天以上才看得出来; 评论 ≥20 或 爆/大爆), 也同一套清洗(priors.is_clean, 复审):
# 合成的、投了流的、评论区走过铺评工单的不算 —— 评论是铺出来 / 买来的, 叫模型学它的写法就是学错了东西(协议: 疑似刷量的
# 别把它的数据当依据; project_now.working 的起量也不数这几种)。published 那一栏照旧有它们(新稿照样要避开这些标题)。
HIT_TIERS = frozenset({"爆", "大爆"})
WORKING_MIN_COMMENTS = 20
WORKING_MIN_AGE_DAYS = 3


def _is_working(stat: dict, t: datetime, now: datetime, boosted=frozenset()) -> bool:
    from . import priors                          # 晚 import: priors 自己也是晚 import store
    if t > now - timedelta(days=WORKING_MIN_AGE_DAYS):
        return False
    if not priors.is_clean(stat, boosted):
        return False
    cc = stat.get("comments_count")
    return stat.get("tier") in HIT_TIERS or (isinstance(cc, (int, float)) and cc >= WORKING_MIN_COMMENTS)


def _working_boosted(sb) -> frozenset:
    """working 一栏要排除的投流事件里的帖(priors.paid_boosted, 进程缓存)。读不到记 WARN、回空(原来的口径); 不抛。"""
    from . import priors
    try:
        got = priors.paid_boosted(sb)
    except Exception:                             # noqa: BLE001 — 增强项, 绝不拖垮简报
        logger.warning("recent titles: paid boost events lookup failed", exc_info=True)
        got = None
    if got is None:
        logger.warning("recent titles: truth_vault.v_paid_boost_events unreadable; boosted-but-unflagged posts may show "
                       "in the working column")
        return frozenset()
    return got


def _sibling_links(sb, project_id: str, have: set[str]) -> tuple[list[dict], frozenset, frozenset]:
    """同一个 TV 项目对着的【别的】写作台项目上的对照(A8, 2026-11-12): 别处写的帖只补录进一个写作台项目(补录目标),
    对上别的方向的稿子的帖挂在那个方向上 —— 写手真在写的那个项目要是不是补录目标, 它的简报就看不到团队这个月发了什么。
    开关开着时 _recent_published 把这些行并进来(published / working 两栏、标题字数那一句都跟着), 一行不抄、指纹不动。

    回 ``(并进来的行, 这次读到的行里不进 working 的 note_id, 这次读到了结论的 note_id)``; 行同本项目那次查询的形状
    (note_id / version_id / match_kind)。后两项把本项目自己的行也算在内(它们本来就在这个 TV 项目里, 同一次读回来了,
    调用方就不用为它们再问一遍)。第二项 = 回流闸挡着的(本项目的、别的项目的都按 postgate.blocked) + 别的项目的行里
    结论那一格是空的 / 不认识的(见下)。

    跨项目的边界只有一条, 钉在两处: 只取 ``tv_project_map`` 里【这个写作台项目】对着的 TV 项目的对照(查询的过滤),
    回来的行再核一遍 TV 项目号(同 core._note_from_link 的纪律) —— 没映射到的 TV 项目的帖一篇都进不来。
    ``have``: 本项目自己那次查询已经有的 note_id(一篇帖只有一行对照, 不会重, 这里再挡一道)。

    回流闸那两格和对照【同一次】读回来: 并进来的行都带着自己的结论, working 一栏不会因为后面哪次读挂了而摆出一篇没看过
    结论的别处的帖。也因此 020 没跑(读不到那两格)或者这次读挂了 → 一行不并, 两栏同今天 —— 开关开着但闸读不到时简报
    不变, 这条对 A8 一样成立。那两格读到了、但这一行还没判过(闸那一步连着几晚没跑成, 或者开关开在第一晚判之前; gate 是空的
    或者不认识的值)也一样: 并进来的行算发出去的标题(要避开), **不进 working** —— 这个项目以前从没见过这篇帖, 「没有结论 =
    同以前」对它就是不摆出来当参照。本项目自己的行照旧(没有结论 = 没有闸时的口径, 照样能进 working)。**不抛**。"""
    from . import postgate                        # 晚 import, 同 tv_gate_blocked_note_ids
    try:
        tv_ids = sorted({str(m["tv_project_id"]) for m in tv_projects_of(sb, project_id) if m.get("tv_project_id")})
        if not tv_ids:
            return [], frozenset(), frozenset()
        rows = (sb.table("tv_note_links").select("note_id, version_id, match_kind, tv_project_id, gate, gate_reasons")
                .in_("tv_project_id", tv_ids).in_("match_kind", sorted(_RECENT_LINK_KINDS))
                .order("matched_at", desc=True).order("note_id")
                .limit(RECENT_LINKS_SCAN).execute()).data or []
    except Exception as exc:                      # noqa: BLE001 — 增强项: 少了它就是今天的样子
        if tv_gate_columns_missing(exc):
            logger.info("recent titles: migration 020 not applied; sibling projects' titles are not added")
        else:
            logger.warning("recent titles: sibling links unreadable (project=%s): %s", project_id,
                           f"{type(exc).__name__}: {exc}"[:200])
        return [], frozenset(), frozenset()
    allowed = set(tv_ids)
    out: list[dict] = []
    blocked: set[str] = set()
    judged: set[str] = set()
    seen = set(have)
    for r in rows:
        nid = r.get("note_id")
        if not nid or str(r.get("tv_project_id")) not in allowed:
            continue
        judged.add(nid)
        # ``have`` 之外的 = 别的项目的行(两次读同一个排序、同一个上限, 本项目的行落在这次里的都在 have 里): 没判过的不当参照
        if postgate.blocked(r, postgate.BLOCKS_DESK) or (nid not in have and r.get("gate") not in postgate.GATES):
            blocked.add(nid)
        if not r.get("version_id") or nid in seen:
            continue
        seen.add(nid)
        out.append({"note_id": nid, "version_id": r["version_id"], "match_kind": r.get("match_kind")})
    return out, frozenset(blocked), frozenset(judged)


def recent_published_titles(sb, project_id: str, *, days: int = 30, limit: int = 20,
                            now: datetime | None = None) -> list[str]:
    """这个写作台项目近 ``days`` 天发出去的标题(tv-sync 对到本项目上的那些; config.RETURN_GATE_ENFORCE 开着时还有同一个
    TV 项目对着的别的写作台项目上的, 见 _sibling_links), 新发的在前。异常原样上抛。

    标题取哪一份: ``ingested`` 的版本就是从这条笔记复制来的, ``versions.title`` 就是发出去的标题; 其余几种对上的是
    写作台那版, 人可能改过标题, 优先 ``tv_edit_diffs.published_title``(013), 没有再退回写作台那版。"""
    return _recent_published(sb, project_id, days=days, limit=limit, now=now)[0]


def _recent_published(sb, project_id: str, *, days: int, limit: int, now: datetime | None,
                      working: int = 0) -> tuple[list[str], list[str]]:
    """``(发出去的标题 新的在前, working 候选标题)``。working 候选按 爆 > 评论数 > 新 排, 最多取 ``working`` 的两倍
    (有的标题为空、有的去重后重复, 由 recent_titles 截到 ``working`` 条); ``working=0`` 时第二项恒为空, 和原来一样。

    回流闸 v1(2026-11-12, 开关 config.RETURN_GATE_ENFORCE, 2026-11-16 起默认开; 关着时这里发的请求和回的东西同原来一字不差):
      · A8 两栏都多读同一个 TV 项目对着的别的写作台项目上的对照(_sibling_links; 回流闸那两格读不到时不并);
      · A4 working 一栏不要回流闸判过、没放行的帖(desk_gate_blocked)。发出去那一栏【不筛】: 那是要避开的标题,
        承诺功效的、后来删了的也是发过的标题。"""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    want = max(limit, 1) * 2                      # 留余量: 有的标题为空、有的去重后重复
    links = [r for r in (sb.table("tv_note_links").select("note_id, version_id, match_kind")
                         .eq("project_id", project_id).in_("match_kind", sorted(_RECENT_LINK_KINDS))
                         .order("matched_at", desc=True).order("note_id")
                         .limit(RECENT_LINKS_SCAN).execute()).data or []
             if r.get("note_id") and r.get("version_id")]
    gate_blocked: frozenset = frozenset()         # 下面这次读顺手带回来的结论(挡着的 / 读到了的), working 一栏用
    gate_seen: frozenset = frozenset()
    if return_gate_on():                          # A8: 同一个 TV 项目对着的别的写作台项目发出去的也算(见 _sibling_links)
        sib, gate_blocked, gate_seen = _sibling_links(sb, project_id, {r["note_id"] for r in links})
        links = links + sib
    if not links:
        return [], []
    ids = [r["note_id"] for r in links]
    when: dict[str, datetime] = {}
    stats: dict[str, dict] = {}
    for i in range(0, len(ids), RECENT_NOTES_CHUNK):
        # comments_count / tier / data_quality_flags 给 working 一栏用(angle cards v2); 照旧不取标题和正文
        for n in (sb.schema("truth_vault").table("notes")
                  .select("note_id, publish_time, comments_count, tier, data_quality_flags")
                  .in_("note_id", ids[i:i + RECENT_NOTES_CHUNK]).execute()).data or []:
            t = _ts(n.get("publish_time"))
            # 上界 = 现在: 排期还没发的(publish_time 在未来)不算
            if t is not None and since <= t <= now:
                when[n["note_id"]] = t
                stats[n["note_id"]] = n
    picked = sorted((r for r in links if r["note_id"] in when),
                    key=lambda r: (when[r["note_id"]], r["note_id"]), reverse=True)[:want]
    if not picked:
        return [], []
    work: list[dict] = []
    if working > 0:
        seen_notes: set[str] = set()
        cands = []
        for r in links:
            nid = r["note_id"]
            if nid in when and nid not in seen_notes and _is_working(stats.get(nid) or {}, when[nid], now):
                seen_notes.add(nid)
                cands.append(r)
        if cands:
            # 投流事件里的帖(投了薯条、没标 paid_promoted 的也在里面)同样不算(复审: 同 priors 的起量标签, priors.is_clean 的
            # boosted)。只在真有候选时读, 和先验共用 priors.paid_boosted 那份进程缓存; 读不到记 WARN、照原来的口径
            boosted = _working_boosted(sb)
            if boosted:
                cands = [r for r in cands if _is_working(stats.get(r["note_id"]) or {}, when[r["note_id"]], now, boosted)]
        if cands:
            # 回流闸(A4): 判过、没放行的帖不进 working(承诺功效的、飞书里删了的、功效题还没答的 …; 原因在 postgate)。
            # published 那一栏不筛 —— 发过的标题照样要避开。开关关着 / 020 没跑 / 读不到 → 回空, 和原来一样。
            # 在截到 working 的两倍之前筛: 挡掉一篇, 后面够格的补上来
            # 上面并别的项目的行时, 这个 TV 项目的对照连着结论一起读回来了(gate_seen); 这里只再问那次没读到的
            # (本项目没接对照表、那次读挂了、排在那次的上限之外的) —— 平时一个请求都不多发
            gated = gate_blocked | desk_gate_blocked(
                sb, [r["note_id"] for r in cands if r["note_id"] not in gate_seen], what="recent titles")
            if gated:
                cands = [r for r in cands if r["note_id"] not in gated]
        cc = (lambda r: stats[r["note_id"]].get("comments_count")
              if isinstance(stats[r["note_id"]].get("comments_count"), (int, float)) else -1)
        work = sorted(cands, key=lambda r: (stats[r["note_id"]].get("tier") in HIT_TIERS, cc(r),
                                            when[r["note_id"]], r["note_id"]), reverse=True)[:max(working, 1) * 2]
    rows = picked + [r for r in work if r not in picked]
    edited_ids = sorted({r["note_id"] for r in rows if r["match_kind"] != "ingested"})
    published: dict[str, str] = {}
    if edited_ids:
        try:
            published = {r["note_id"]: r.get("published_title") or "" for r in
                         (sb.table("tv_edit_diffs").select("note_id, published_title")
                          .in_("note_id", edited_ids).execute()).data or []}
        except Exception as exc:                  # noqa: BLE001 — 013 没跑 / 读挂了: 退回写作台那版标题
            logger.warning("recent titles: tv_edit_diffs unreadable (%s), using desk titles",
                           f"{type(exc).__name__}: {exc}"[:200])
    vids = sorted({str(r["version_id"]) for r in rows})
    drafts = {str(r["id"]): r.get("title") or "" for r in
              (sb.table("versions").select("id, title").in_("id", vids).execute()).data or []}

    def title(r) -> str:
        return ((published.get(r["note_id"]) if r["match_kind"] != "ingested" else "")
                or drafts.get(str(r["version_id"])) or "")
    return [title(r) for r in picked], [title(r) for r in work]


def recent_drafted_titles(sb, project_id: str, *, days: int = 14, limit: int = 20,
                          now: datetime | None = None) -> list[str]:
    """这个项目近 ``days`` 天在写作台里写过的标题(每个 item 取定稿 / 最新那版), 新的在前。异常原样上抛。
    窗口按【那一版自己的时间】切, 不按批次建的时间(codex review on aw#112): 改稿是往老 item 上加一版, 批次还是
    原来那个 —— 按批次切的话, 昨天改的一篇老稿就漏了。所以批次往前多看几倍天数, 再按版本时间筛。

    补录副本(``batches.params.source == 'ingest'``)不算: 那是发出去的帖抄回来的, 已经在 published 里了 ——
    而且 ingest 目标项目里副本比真写的多(B-19), 不先排掉的话这一栏全是 TV 的影子。先取批次在 Python 里认副本
    (params 是 jsonb, 在假件和老行里可能是字符串, 同 is_ingest_batch), 再按批次取 item, 只取标题不取正文。"""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    batches = (sb.table("batches").select("id, params, created_at")
               .eq("project_id", project_id).gte("created_at", (now - timedelta(days=days * 4)).isoformat())
               .order("created_at", desc=True).order("id", desc=True)
               .limit(RECENT_BATCHES_MAX).execute()).data or []
    ids = [b["id"] for b in batches if b.get("id") and not is_ingest_batch(b)][:100]
    if not ids:
        return []
    items = (sb.table("items").select("id, best_version_id, created_at, versions(id, title, version_num, created_at)")
             .in_("batch_id", ids).order("created_at", desc=True).order("id", desc=True)
             .limit(RECENT_DRAFT_ITEMS_MAX).execute()).data or []
    rows: list[tuple[datetime, str]] = []
    for item in items:
        versions = item.get("versions") or []
        if not versions:
            continue
        best = item.get("best_version_id")
        chosen = next((v for v in versions if v.get("id") == best), None)
        if chosen is None:
            chosen = max(versions, key=lambda v: v.get("version_num") or 0)
        t = _ts(chosen.get("created_at")) or _ts(item.get("created_at"))
        if t is not None and t >= since:
            rows.append((t, chosen.get("title") or ""))
    rows.sort(key=lambda r: r[0], reverse=True)
    return [title for _, title in rows]


def recent_titles(sb, project_id: str, *, published_days: int = 30, drafted_days: int = 14,
                  limit: int = 20, now: datetime | None = None, working: int = 0) -> dict:
    """``{"published": [...], "drafted": [...]}``: 每条截到 40 字, 去重(drafted 里不再出现 published 有的), 两栏合计
    最多 ``limit`` 条。两栏各有份额: 写过的留 ``limit`` 的 2/5(20 条里 8 条), 发出去的占其余; 哪一栏不够, 空出来的
    给另一栏。
    ⚠️ 不能"发出去的先占满"(10-20 review): 活跃项目 30 天里对上的笔记远超 20 条, 那样写过的一栏永远是空的 ——
    而昨天写了还没发的那几篇(发布一般滞后 1-3 天)正是下一批最容易撞的。

    ``working`` > 0(angle cards v2 §3.5)时多一栏 ``"working"``: 发出去的里面发出三天以上、评论 ≥20 或标了爆的, 最多
    ``working`` 条, 同样截到 40 字、去重。它不占 ``limit`` 的份额 —— 活跃项目里发出去那栏只装得下最近三四天的, 三天以上
    的正好被截掉, 所以 working 从整个窗口里挑, 不从截过的那栏里挑; drafted 里也不再出现 working 有的。默认 0: 返回形状
    和原来一个键都不差。

    两栏各自兜底: truth_vault 读不到(Exposed schemas 没有它 / 本地库)不该连写作台自己写过的那栏一起丢 ——
    这只是给模型的参照, 少一栏照样有用。挂了的那栏记 WARN、回空(working 跟着发出去那栏一起空)。"""
    cols: dict[str, list[str]] = {"published": [], "drafted": [], "working": []}
    working = max(int(working or 0), 0)

    def _published(sb, project_id, *, days, limit, now):
        return _recent_published(sb, project_id, days=days, limit=limit, now=now, working=working)

    def _drafted(sb, project_id, *, days, limit, now):
        return recent_drafted_titles(sb, project_id, days=days, limit=limit, now=now), []

    for key, fn, days in (("published", _published, published_days),
                          ("drafted", _drafted, drafted_days)):
        try:
            raw, extra = fn(sb, project_id, days=days, limit=limit, now=now)
        except Exception as exc:                  # noqa: BLE001
            logger.warning("recent %s titles failed (project=%s): %s", key, project_id,
                           f"{type(exc).__name__}: {exc}"[:200])
            continue
        for col, titles in ((key, raw), ("working", extra)):
            seen: set[str] = set()                # 每栏自己先去重
            for t in titles:
                t = _clean_title(t)
                k = _title_key(t)
                if k and k not in seen:
                    seen.add(k)
                    cols[col].append(t)
    work = cols["working"][:working]
    # ⚠️ 先定两栏各留几条, 再拿"真留下来的"发出去的标题给写过的去重(codex review on aw#112): 原来一边去重一边
    # 往 seen 里塞, 发出去那栏后来被截掉的标题照样挡掉写过栏里同名的那篇 —— 两边都不出现。发出去的多留一条,
    # 写过的只会少不会多, 所以来回两三轮就定了。
    limit = max(limit, 0)
    pub_all = cols["published"]
    work_keys = {_title_key(t) for t in work}
    dr_all = [t for t in cols["drafted"] if _title_key(t) not in work_keys]
    n_pub = min(len(pub_all), limit - min(len(dr_all), limit * 2 // 5))
    while True:
        kept = {_title_key(t) for t in pub_all[:n_pub]}
        drafted = [t for t in dr_all if _title_key(t) not in kept][:limit - n_pub]
        grow = min(len(pub_all), limit - len(drafted))
        if grow <= n_pub:
            out = {"published": pub_all[:n_pub], "drafted": drafted}
            if working:
                out["working"] = work
            return out
        n_pub = grow


# ── 最近打过分的稿子在特征题上答了什么: 简报里的 recent_structure(2026-10-20, 问哪几题见 deskcore/structure.py) ──────
# 每篇打分的稿子 Jev 都答一遍 TV 的特征题库, 写进 truth_vault.note_feature_answers(subject_type = 'aw_version',
# subject_id = versions.id::text, run_tag = 'primary', extractor = 'jev:<模型版本>'; judge_client.build_draft_request
# 和 Jev 的 judge/core.ledger_rows)。写作台回包里本来就有这份 profile, 但从来没存 —— 直接回账本读, 不另存一份。
# 和 recent_titles 同一条纪律: 三步(批次 → 版本 id 与时间 → 答案), 只取 id、时间和答案列,
# 不取正文, 也不取 evidence(那是稿子原文片段)。答案那一步翻页(见 STRUCTURE_VERSIONS_MAX), 一轮是一页加一次空页。
# 最近 STRUCTURE_ITEMS_MAX 篇里有答案的凑不够 ``limit``(30)篇、更早的稿子或没问过的旧版本还有, 就往下再问一轮, 最多
# STRUCTURE_ROUNDS_MAX 轮(见 recent_structure_answers)。⚠️ 不只是 judge 停过才这样(codex review on aw#115): judge 不覆盖
# 的项目 —— 没配 judge、tv_project_map 没映射(一篇都不判)—— 每次开项目都问满这几轮, 多几趟空请求、什么也换不来; 只判了
# 一部分的(judge 刚接上)也常要多问一两轮。有界(每轮 id 封顶、最多三轮), 换的是 judge 停过一阵之后这一栏不空。补问的
# 那几轮失败不丢第一轮找到的。
STRUCTURE_BATCH_DAYS = 60
STRUCTURE_ITEMS_MAX = 60          # 一轮最多看这么多篇
STRUCTURE_ROUNDS_MAX = 3
# 一次 .in_() 最多带这么多个版本 id。⚠️ 行数不是 6 题 × 80 = 480 就封顶(codex review on aw#115): 主键是
# (subject, 题, 题目版本, extractor, run_tag), Jev 换过模型重判一次就多一整套行(jev:<新版本>), 题库升了题目版本旧行也留着
# —— 三代就是 1,440 行, 过了 PostgREST 的 db-max-rows(1000), 原来不排序 .limit(1000) 会静默截掉一截, 最新那代答案、
# 甚至整篇稿子都可能在挑最新之前就没了。所以按主键剩下那几列排好序翻页(_paged), 一行不丢。
STRUCTURE_VERSIONS_MAX = 80
# 候选上限按不同 item 计; 不能先截版本行, 否则少数多次改稿会挤掉其它篇。
STRUCTURE_CANDIDATE_ITEMS_MAX = STRUCTURE_ITEMS_MAX * STRUCTURE_ROUNDS_MAX
# 三轮最多问这么多版, 更老的版本不占内存; 版本扫描仍继续, 直到取够不同 item 或窗口耗尽。
STRUCTURE_VERSIONS_PER_ITEM_MAX = STRUCTURE_VERSIONS_MAX * STRUCTURE_ROUNDS_MAX


def recent_structure_answers(sb, project_id: str, *, questions: dict[str, tuple[int, frozenset]],
                             bank_version: str, limit: int = 30, days: int = STRUCTURE_BATCH_DAYS,
                             now: datetime | None = None) -> list[dict[str, str]]:
    """本项目最近 ``limit`` 篇打过分的稿子各答了什么, 新的在前: ``[{题目 id: 答案}, ...]``。批次、版本和第一轮答案的
    异常原样上抛; 往下补问的那几轮失败只记一条 warning, 用前面几轮找到的。

    ``questions`` = {题目 id: (题目版本, 合法答案)}: 版本对不上、答案为空(无效)或不在合法答案里的行都不算。
    一个 item 算一篇, 取它最新的、有答案的那一版(改稿是往同一个 item 上加一版, 每一版都判过一次, 全算会让改得多的
    那篇占好几票)。补录副本(``source == 'ingest'``)不算, 那是发出去的帖抄回来的, 也不经过 judge。
    同一篇同一题有好几行(Jev 换过模型版本)时取最后抽的那一行。

    窗口按【版本自己的时间】切, 不按批次建的时间(codex review on aw#115, 同 recent_drafted_titles 那条): 改稿是往老
    item 上加一版, 批次还是原来那个。直接按版本时间取候选, 联表只核项目归属和认补录副本, 不按批次年龄或数量筛。
    答案那一次 .in_() 的版本 id 按 item 摊(codex review on aw#115): 先给每篇最新的一版, 有空再给每篇次新的一版……
    原来是在整批版本上按时间截 80 个再一篇一票, 改过几轮的一篇占好几个名额 —— 30 篇各三版只剩 27 篇, 一篇改了几十轮的
    能把窗口压到 12 篇以下。
    没判出答案的稿子不占名额(codex review on aw#115): 原来先截最近 STRUCTURE_ITEMS_MAX 篇再问答案, judge 停过一阵、
    最近 60 篇都没答案的话这一栏就是空的 —— 窗口里明明还有 30 篇更早的、判过的。所以一轮问完凑不够 ``limit`` 篇, 就把
    还没找到答案、也还有版本没问过的那些篇接着排下一轮(上一轮没轮到的旧版本在前, 再往后是更早的稿子), 最多
    STRUCTURE_ROUNDS_MAX 轮; 每轮还是按篇摊、id 封顶。"""
    if not questions:
        return []
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    pages = _paged_iter(lambda off, lim: (
        sb.table("versions").select("id, item_id, created_at, items!inner(batches!inner(project_id, params))")
        .eq("items.batches.project_id", project_id).gte("created_at", since.isoformat())
        .or_("params->>source.is.null,params->>source.neq.ingest", reference_table="items.batches")
        .order("created_at", desc=True).order("id", desc=True).range(off, off + lim - 1)))
    by_item: dict[str, list[tuple[datetime, str, str]]] = {}     # item id → [(版本时间, item id, 版本 id)]
    for page in pages:
        for v in page:
            if is_ingest_batch((v.get("items") or {}).get("batches")):   # 老行的 params 还可能是 JSON 字符串
                continue
            t = _ts(v.get("created_at"))
            if v.get("id") and v.get("item_id") and t is not None and t >= since:
                lane = by_item.setdefault(str(v["item_id"]), [])
                if len(lane) < STRUCTURE_VERSIONS_PER_ITEM_MAX:
                    lane.append((t, str(v["item_id"]), str(v["id"])))
                if len(by_item) >= STRUCTURE_CANDIDATE_ITEMS_MAX:
                    break
        if len(by_item) >= STRUCTURE_CANDIDATE_ITEMS_MAX:
            break
    # 每篇一条道, 道内新的在前; 道按最新那一版排, 最近改过 / 写过的在前
    lanes = sorted((sorted(vs, key=lambda c: (c[0], c[2]), reverse=True) for vs in by_item.values()),
                   key=lambda vs: (vs[0][0], vs[0][2]), reverse=True)
    asked = [0] * len(lanes)                        # 每条道已经问过前几版
    judged: set[str] = set()                        # 已经找到有答案那一版的 item
    cands: list[tuple[datetime, str, str]] = []
    by_version: dict[str, dict[str, str]] = {}
    for rnd in range(STRUCTURE_ROUNDS_MAX):
        # 这一轮: 还没找到答案、还有版本没问过的前 STRUCTURE_ITEMS_MAX 篇, 一层一层轮着取, 直到 id 封顶
        open_ = [k for k, vs in enumerate(lanes) if vs[0][1] not in judged and asked[k] < len(vs)][:STRUCTURE_ITEMS_MAX]
        picked = [(k, lanes[k][asked[k] + depth])
                  for depth in range(max((len(lanes[k]) - asked[k] for k in open_), default=0))
                  for k in open_ if asked[k] + depth < len(lanes[k])][:STRUCTURE_VERSIONS_MAX]
        if not picked:
            break
        try:
            got = _feature_answers(sb, [c[2] for _k, c in picked], questions, bank_version)
        except Exception:
            if not rnd:
                raise                               # 第一轮就读不到: 账本读不到, 这一栏不带(调用方兜着)
            # 往下补问是锦上添花(codex review on aw#115): 这一趟一时失败, 前面几轮找到的照用 —— 只问一轮时它们本来就交得出去
            logger.warning("recent structure 第 %d 轮补问答案失败, 用前面几轮找到的 %d 篇 (project=%s)",
                           rnd + 1, len(judged), project_id, exc_info=True)
            break
        for k, c in picked:                         # 每条道取走的是它还没问过的最前面几版
            asked[k] += 1
            cands.append(c)
        by_version.update(got)
        judged.update(c[1] for _k, c in picked if c[2] in by_version)
        if len(judged) >= limit:
            break
    cands.sort(key=lambda c: (c[0], c[2]), reverse=True)
    out: list[dict[str, str]] = []
    taken: set[str] = set()
    for _t, iid, vid in cands:
        if iid in taken or vid not in by_version:
            continue
        taken.add(iid)
        out.append(by_version[vid])
        if len(out) >= limit:
            break
    return out


def _feature_answers(sb, vids: list[str], questions: dict[str, tuple[int, frozenset]],
                     bank_version: str) -> dict[str, dict[str, str]]:
    """这几版在特征题上的有效答案: ``{版本 id: {题目 id: 答案}}``, 一个有效答案都没有的版本不在里面。"""
    rows = _paged(lambda off, lim: (
        sb.schema("truth_vault").table("note_feature_answers")
        .select("subject_id, question_id, question_version, answer, extractor, extracted_at")
        .eq("subject_type", "aw_version").eq("run_tag", "primary").eq("bank_version", bank_version)
        .in_("question_id", sorted(questions)).in_("subject_id", vids)
        # subject_type / run_tag 上面钉死了, 剩下这四列就是主键: 排序唯一, 翻页不漏不重
        .order("subject_id").order("question_id").order("question_version").order("extractor")
        .range(off, off + lim - 1)))
    best: dict[tuple[str, str], tuple[datetime, str]] = {}      # (版本 id, 题) → (抽取时间, 答案)
    for r in rows:
        qid, ans = r.get("question_id"), str(r.get("answer") or "").strip()
        ver, allowed = questions.get(qid, (None, ()))
        # 只认 Jev 的行: 别的抽取器(以后 TV 要是也给稿子抽)口径不同, 不能混着算占比(D-106 #1 同一条纪律)
        if (r.get("question_version") != ver or ans not in allowed
                or not str(r.get("extractor") or "").startswith("jev:")):
            continue
        key = (str(r.get("subject_id")), qid)
        at = _ts(r.get("extracted_at")) or datetime.min.replace(tzinfo=timezone.utc)
        if key not in best or at > best[key][0]:
            best[key] = (at, ans)
    by_version: dict[str, dict[str, str]] = {}
    for (vid, qid), (_at, ans) in best.items():
        by_version.setdefault(vid, {})[qid] = ans
    return by_version


# ── 补录锁(migrations/009): 跨进程互斥, 按项目一行, 带 TTL ─────────────────

def try_ingest_lock(sb, project_id: str, holder: str, ttl_seconds: int) -> bool | None:
    """拿补录锁。True 拿到 / False 别人持有 / **None = 锁 RPC 还没部署**(调用方
    退回进程内锁并记一条 warning, 不能把"没部署"当成"拿到")。"""
    try:
        res = sb.rpc("deskcore_ingest_lock", {
            "_project_id": project_id, "_holder": holder,
            "_ttl_seconds": int(ttl_seconds)}).execute()
    except Exception as exc:                        # noqa: BLE001
        if rpc_missing(exc):
            return None
        raise
    data = res.data
    if isinstance(data, list):
        data = data[0] if data else False
    return bool(data)


def ingest_unlock(sb, project_id: str, holder: str) -> bool:
    try:
        res = sb.rpc("deskcore_ingest_unlock",
                     {"_project_id": project_id, "_holder": holder}).execute()
    except Exception as exc:                        # noqa: BLE001
        if rpc_missing(exc):
            return False
        raise
    data = res.data
    if isinstance(data, list):
        data = data[0] if data else False
    return bool(data)


# ── 项目背景卡(migrations/024, 2026-12-01 owner 定, D-193; docs/deskcore.md §3.47) ──────────────────────────────────
# 团队贴的资料一版一行存进 autowriter.project_context, 三省六部的 worker 整理成卡(deskcore/context.py 是卡的格式和渲染)。
# 这里只存资料、读卡: 写作台一次模型都不调。几条规矩:
#   · 资料原样存(只去掉首尾空白)。一段 ≤ CONTEXT_PART_MAX_CHARS; 一版最多 CONTEXT_PARTS_MAX 段、拼起来 ≤
#     CONTEXT_MATERIALS_MAX_CHARS。超了整段不收(ContextInputError, 一行不写), 不截断 —— 截掉的那半可能正是红线;
#   · 同一段(sha256)已经在最新那一版里(攒着的 / 整理中的 / 整理好的)就不再存, 回 duplicate: 写手换个对话把同一份 brief
#     再贴一遍, 不该再花一次整理的钱。最新那一版是整理失败的, 再贴同一段算重试。**同一段带着新的策略方向再来**(和那一版记的
#     不一样; 复审 r2 12-01: 原来回 duplicate、方向悄悄丢了): 那一版还攒着就把方向改进去(比较并替换, 去抖从这一刻重新算);
#     已经在整理 / 整理好了就开新的一版, 方向当一段存、同时记进 direction(同只给方向那一路), 回执 ``new_direction`` 是 True;
#   · 有攒着的一版(pending)就并进去; 没有就开新的一版: 版本号 = 这个项目用过的最大版本号 + 1, 先把上一版(整理中 / 整理好的 /
#     失败的, 不算退掉的)的资料带过来(carried), 再接上这一段 —— 只贴一段补充, 新卡也照全部资料整理。放不下时先丢最早
#     带过来的几段, 这一次贴的一段都不丢; 这一次贴的自己就放不下才拒。丢了几段记在回执的 ``dropped`` 里(工具和 CLI 都
#     照实说, 那几段里可能有客户的禁用说法);
#   · 对话里、CLI 里每进来一段, claimable_at 推到 CONTEXT_DEBOUNCE_SEC 秒之后: 分几段贴的资料攒成一版再整理。运营面板传的
#     文件(src = ops)一次就是完整的一份, 没有「下一段」要等: claimable_at 就是现在(2026-12-22, 原来白等 90 秒); 那一版里
#     还攒着对话 / CLI 刚贴的段时照旧等(后面可能还有);
#   · 并进 pending 是比较并替换(materials_sha 和 updated_at 都没变才写), 新开一版撞了唯一索引就重读再来; 几次都撞上报 ContextBusy;
#   · 一份资料切出来的几段(运营面板传的文件)用 insert_context_batch 一次读、一次写: 这几段都算这一次贴的, 不会被同一次的
#     后几段挤掉; 要么全存下、要么一段都没存;
#   · 日志里只有版本号、段数、字数、sha 的前 8 位, 没有资料的字。
CONTEXT_TABLE = "project_context"
CONTEXT_PART_MAX_CHARS = 12000
CONTEXT_PARTS_MAX = 4
CONTEXT_MATERIALS_MAX_CHARS = 40000
CONTEXT_DIRECTION_MAX_CHARS = 2000
CONTEXT_DEBOUNCE_SEC = 90
CONTEXT_PART_SEP = "\n\n"
CONTEXT_STATUSES = ("pending", "building", "ready", "failed", "retired")
CONTEXT_OPEN = ("pending", "building")
CONTEXT_LIVE = ("pending", "building", "ready", "failed")
# 这一段从哪来, 只记在 parts 那一列的 JSON 里(``src``)。024 对它没有 CHECK(parts 是 JSONB, 不是一列), 所以 2026-12-12 加
# ``ops``(运营面板传的文件, deskcore/opsdoc.py, docs/deskcore.md §3.55)不用改库。
CONTEXT_SOURCES = ("tool", "cli", "ops")
CONTEXT_RETRIES = 3
_CONTEXT_SRC_COLS = "id, project_id, version, status, materials, parts, direction, materials_sha, updated_at"
_CONTEXT_READ_COLS = "id, project_id, version, status, card, error_class, created_at, ready_at"
CONTEXT_LIST_COLS = ("id, project_id, version, status, parts, card, attempts, error_class, "
                     "created_at, updated_at, ready_at, retired_at")
CONTEXT_SHOW_COLS = ("id, project_id, version, status, parts, direction, card, review, run, attempts, error_class, "
                     "created_at, updated_at, ready_at, retired_at")


class ContextInputError(ValueError):
    """贴来的资料不收(空 / 一段太长 / 一版的段数或字数超了 / 方向太长)。一行没写。工具层映成 400(InvalidInput)。
    话是说给写手的, 不带资料原文。"""


class ContextBusy(RuntimeError):
    """同一个项目同时有几次在存资料, 重试 CONTEXT_RETRIES 次还是撞上。这一段没写进去, 稍后再贴一次。"""


def context_table_missing(exc: Exception) -> bool:
    """024 没跑(点名 project_context 的缺表报错)。只认这张表 —— 别的缺表 / 权限 / 连接错误照旧当故障。"""
    msg = str(exc).lower()
    return CONTEXT_TABLE in msg and ("pgrst205" in msg or "does not exist" in msg)


def _unique_violation(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "23505" in msg or "duplicate key" in msg


def _sha256(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _context_parts(row: dict | None) -> list[tuple[dict, str]]:
    """一行的资料按段切回来: [(这一段的记录, 这一段的原文)]。记录和原文对不上(位置越界、字数不符、sha 不符)的那一段不要 ——
    宁可少带一段, 不把拼错的字带进下一版。"""
    if not row:
        return []
    materials = row.get("materials") or ""
    parts = row.get("parts")
    if isinstance(parts, str):
        try:
            parts = json.loads(parts)
        except ValueError:
            parts = []
    out = []
    for p in parts if isinstance(parts, list) else []:
        if not isinstance(p, dict):
            continue
        try:
            start, n = int(p.get("offset")), int(p.get("chars"))
        except (TypeError, ValueError):
            continue
        text = materials[start:start + n] if 0 <= start and 0 < n else ""
        if len(text) == n and _sha256(text) == p.get("sha"):
            out.append((dict(p), text))
    return out


def _context_join(entries: list[tuple[dict, str]]) -> tuple[str, list[dict]]:
    """几段拼成一版。每一段都写上 ``card_fit``(这一版写作台的卡预算规矩, context.CARD_FIT): 三省六部看到才把事实全留在卡上。"""
    texts, parts, pos = [], [], 0
    for meta, text in entries:
        if texts:
            pos += len(CONTEXT_PART_SEP)
        parts.append({**{k: meta[k] for k in ("sha", "at", "src") if k in meta},
                      "chars": len(text), "offset": pos, "carried": bool(meta.get("carried")),
                      "card_fit": CARD_FIT})
        texts.append(text)
        pos += len(text)
    return CONTEXT_PART_SEP.join(texts), parts


def _context_fit(entries: list[tuple[dict, str]]) -> list[tuple[dict, str]]:
    """放进一版的上限(段数、拼起来的字数)。先丢最早带过来的(carried); 这一次贴的放不下就拒。丢了几段 = 进来的段数 -
    回去的段数(调用方自己数)。"""
    def fits(es):
        return (len(es) <= CONTEXT_PARTS_MAX
                and len(CONTEXT_PART_SEP.join(t for _m, t in es)) <= CONTEXT_MATERIALS_MAX_CHARS)
    entries = list(entries)
    while not fits(entries):
        i = next((k for k, (m, _t) in enumerate(entries) if m.get("carried")), None)
        if i is None:
            fresh = len(entries)
            chars = len(CONTEXT_PART_SEP.join(t for _m, t in entries))
            raise ContextInputError(
                f"这一版的资料放不下了: 加上这一段一共 {fresh} 段、{chars} 字, 一版最多 {CONTEXT_PARTS_MAX} 段、"
                f"{CONTEXT_MATERIALS_MAX_CHARS} 字。这一段没存; 已经存下的照样会整理成卡。还有要补的, 等这一版整理好"
                "(几分钟)之后再贴, 那时会开新的一版。")
        del entries[i]
    return entries


# 一行太长、只能从中间切开时, 在这几个句末标点后面切(后面紧跟的收尾引号、括号一起带上), 不从半句切开
_CONTEXT_SENTENCE_ENDS = frozenset("。！？!?；;…")
_CONTEXT_CLOSERS = frozenset("」』”’）)】》\"'")


def _context_cut(line: str, cap: int) -> int:
    """一行超过 ``cap`` 字时第一段切在哪: 后半截(cap 的一半往后)里最后一个句末标点之后; 没有就硬切在 ``cap``。"""
    for i in range(cap - 1, cap // 2 - 1, -1):
        if line[i] in _CONTEXT_SENTENCE_ENDS:
            j = i + 1
            while j < cap and line[j] in _CONTEXT_CLOSERS:
                j += 1
            return j
    return cap


def context_chunks(text: str, cap: int = CONTEXT_PART_MAX_CHARS) -> list[str]:
    """一份资料按行切成每段不超过 ``cap`` 字的几段。只在换行符 ``\\n`` 处分开, 行里的字(回车、全角空格、别的分隔符)原样
    留着; 一行本身超长的, 在后半截最后一个句末标点之后切, 没有句末标点才硬切。每段存的时候去掉首尾空白
    (insert_context_part), 所以段和段之间那个换行、段首段尾的空白不留。CLI 的 context-submit 和运营面板传的文件
    (deskcore/opsdoc.py)都用它。"""
    chunks, cur = [], ""
    for line in (text or "").strip().split("\n"):
        while len(line) > cap:
            if cur:
                chunks.append(cur)
                cur = ""
            cut = _context_cut(line, cap)
            chunks.append(line[:cut])
            line = line[cut:]
        if cur and len(cur) + 1 + len(line) > cap:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur.strip():
        chunks.append(cur)
    return [c for c in chunks if c.strip()]


def _context_live_rows(sb, project_id: str) -> list[dict]:
    return list((sb.table(CONTEXT_TABLE).select(_CONTEXT_SRC_COLS)
                 .eq("project_id", project_id).in_("status", list(CONTEXT_LIVE))
                 .order("version", desc=True).limit(6).execute()).data or [])


def _context_max_version(sb, project_id: str) -> int:
    rows = (sb.table(CONTEXT_TABLE).select("version").eq("project_id", project_id)
            .order("version", desc=True).limit(1).execute()).data or []
    try:
        return int(rows[0]["version"]) if rows else 0
    except (KeyError, TypeError, ValueError):
        return 0


def _context_cas(q, row: dict):
    """改攒着的那一版时的比较并替换条件: 还攒着、资料没变、而且从读到现在这一行没被改过(``updated_at`` 每写一次都换)。
    只比 materials_sha 不够(Codex 复审 12-11 的 P2): insert_context_batch 把「带过来的」段改成这一次贴的, 资料一字不差、
    sha 不变 —— 读得早的另一次贴照样写得上去, 又把那几段当带过来的挤掉。读回来没有 updated_at(测试里手搭的行)就只比前两样。"""
    q = q.eq("id", row["id"]).eq("status", "pending").eq("materials_sha", row.get("materials_sha") or "")
    if row.get("updated_at"):
        q = q.eq("updated_at", row["updated_at"])
    return q


def _context_write(sb, project_id: str, entries: list[tuple[dict, str]], *, pending: dict | None,
                   newest: dict | None, direction: str, hints: dict | None,
                   at: datetime, wait: bool = True) -> tuple[int, str, list[dict]] | None:
    """把放得下的这几段写进库(insert_context_part / insert_context_batch 共用): 有攒着的那一版就比较并替换地改它
    (带了方向才改方向), 没有就开新的一版(方向 = 给的方向, 没给就沿用 ``newest`` 的)。``wait`` 假 = 不会再有下一段, 马上就能
    整理(claimable_at 就是现在)。回 ``(版本号, 资料, parts)``;
    比较并替换没写上、新开一版撞了唯一索引回 None —— 调用方重读再来。别的错原样上抛。"""
    materials, parts = _context_join(entries)
    payload = {"materials": materials, "parts": parts, "materials_sha": _sha256(materials),
               "claimable_at": (at + timedelta(seconds=CONTEXT_DEBOUNCE_SEC if wait else 0)).isoformat(),
               "updated_at": at.isoformat()}
    if hints:
        payload["hints"] = hints
    if pending:
        if direction:
            payload["direction"] = direction
        res = _context_cas(sb.table(CONTEXT_TABLE).update(payload), pending).execute()
        if not (res.data or []):
            return None                                 # 别人刚并进去一段, 或者 worker 刚领走: 重读再来
        return pending.get("version"), materials, parts
    version = max(_context_max_version(sb, project_id), 0) + 1
    payload.update({"project_id": project_id, "version": version, "status": "pending",
                    "direction": direction or ((newest or {}).get("direction") or "")})
    try:
        sb.table(CONTEXT_TABLE).insert(payload).execute()
    except Exception as exc:                            # noqa: BLE001
        if _unique_violation(exc):
            return None                                 # 同一个项目同时开了一版(或者版本号撞了): 重读再来
        raise
    return version, materials, parts


def insert_context_part(sb, project_id: str, text: str, *, direction: str = "", source: str = "tool",
                        now: datetime | None = None, hints: dict | None = None) -> dict:
    """存一段资料(见上面那段规矩)。回执只有数: ``{version, part, parts, received_chars, total_chars, carried, status,
    duplicate, dropped, new_direction}`` —— ``part`` 是这一段在这一版「这一次贴的」里排第几, ``status`` 是 queued(攒着, 等着整理) /
    building / ready(重复的那一段已经在整理中 / 整理好的那一版里), ``dropped`` 是为了放下这一段丢掉了几段早先带过来的,
    ``new_direction`` 是这一段重复了、但带来的新策略方向记下了(改进攒着的那一版, 或者当一段开了新的一版; 那时 ``status`` 是
    queued)。异常: ContextInputError(不收) / ContextBusy(撞上了) / 别的原样上抛(缺表由调用方用 context_table_missing 认)。

    ``hints`` 是这个项目的品类线索(priors.context_category_hint; 12-02 D-193 补): 开新的一版、并进攒着的那一版时写进 hints 列;
    None 不写(不抹掉已有的)。"""
    hints = hints if isinstance(hints, dict) and hints else None
    text = (text or "").strip()
    direction = (direction or "").strip()
    if not text:
        raise ContextInputError("资料是空的, 没有存。")
    if len(text) > CONTEXT_PART_MAX_CHARS:
        raise ContextInputError(
            f"这一段 {len(text)} 字, 一段最多 {CONTEXT_PART_MAX_CHARS} 字。这一段没存: 分成几段、每段不超过 "
            f"{CONTEXT_PART_MAX_CHARS} 字, 一段一段原样贴(一版最多 {CONTEXT_PARTS_MAX} 段)。")
    if len(direction) > CONTEXT_DIRECTION_MAX_CHARS:
        raise ContextInputError(f"策略方向 {len(direction)} 字, 最多 {CONTEXT_DIRECTION_MAX_CHARS} 字。这一段没存: "
                                "方向写短一点, 长的那部分当资料贴。")
    source = source if source in CONTEXT_SOURCES else "tool"
    sha = _sha256(text)
    for _attempt in range(CONTEXT_RETRIES):
        rows = _context_live_rows(sb, project_id)
        newest = rows[0] if rows else None
        part, part_sha, new_direction = text, sha, False
        if newest and newest.get("status") in ("pending", "building", "ready") and any(
                m.get("sha") == sha for m, _t in _context_parts(newest)):
            entries = _context_parts(newest)
            at = now or datetime.now(timezone.utc)
            if not direction or direction == (newest.get("direction") or "").strip():
                logger.info("context part duplicate (project=%s version=%s sha=%s)",
                            project_id, newest.get("version"), sha[:8])
                return {"version": newest.get("version"), "part": None, "parts": len(entries),
                        "received_chars": len(text), "total_chars": len(newest.get("materials") or ""),
                        "carried": sum(1 for m, _t in entries if m.get("carried")),
                        "status": "queued" if newest.get("status") == "pending" else newest.get("status"),
                        "duplicate": True, "dropped": 0, "new_direction": False}
            if newest.get("status") == "pending":
                # 资料一样、方向是新的, 那一版还攒着: 只把方向改进去(比较并替换: 还攒着、资料没被别人并过)
                res = _context_cas(sb.table(CONTEXT_TABLE)
                                   .update({"direction": direction, "updated_at": at.isoformat(),
                                            "claimable_at": (at + timedelta(seconds=CONTEXT_DEBOUNCE_SEC)).isoformat()}),
                                   newest).execute()
                if not (res.data or []):
                    continue                            # 别人刚并进去一段, 或者 worker 刚领走: 重读再来
                logger.info("context direction updated on a duplicate part (project=%s version=%s sha=%s chars=%d)",
                            project_id, newest.get("version"), sha[:8], len(direction))
                return {"version": newest.get("version"), "part": None, "parts": len(entries),
                        "received_chars": len(text), "total_chars": len(newest.get("materials") or ""),
                        "carried": sum(1 for m, _t in entries if m.get("carried")), "status": "queued",
                        "duplicate": True, "dropped": 0, "new_direction": True}
            # 已经在整理 / 整理好了: 开新的一版, 方向当一段存、同时记进 direction(同只给方向那一路)
            part, part_sha, new_direction = direction, _sha256(direction), True
        at = now or datetime.now(timezone.utc)
        meta = {"sha": part_sha, "at": at.isoformat(timespec="seconds"), "src": source, "carried": False}
        pending = newest if newest and newest.get("status") == "pending" else None
        if pending:
            before = _context_parts(pending) + [(meta, part)]
        else:
            # 上一版里和这一段一样的那段不再带(失败之后原样再贴一次: 新的一版里只有一份)
            before = [({**m, "carried": True}, t) for m, t in _context_parts(newest) if m.get("sha") != part_sha]
            before.append((meta, part))
        entries = _context_fit(before)
        dropped = len(before) - len(entries)
        written = _context_write(sb, project_id, entries, pending=pending, newest=newest, direction=direction,
                                 hints=hints, at=at)
        if written is None:
            continue
        version, materials, parts = written
        fresh = [p for p in parts if not p.get("carried")]
        logger.info("context part stored (project=%s version=%s part=%d/%d chars=%d total=%d dropped=%d sha=%s%s)",
                    project_id, version, len(fresh), len(parts), len(part), len(materials), dropped, part_sha[:8],
                    " direction_for_duplicate=" + sha[:8] if new_direction else "")
        return {"version": version, "part": len(fresh), "parts": len(parts), "received_chars": len(text),
                "total_chars": len(materials), "carried": len(parts) - len(fresh), "status": "queued",
                "duplicate": new_direction, "dropped": dropped, "new_direction": new_direction}
    raise ContextBusy("这个项目同时有几次在存资料, 这一段没存上; 稍后原样再贴一次。")


def insert_context_batch(sb, project_id: str, texts, *, direction: str = "", source: str = "tool",
                         now: datetime | None = None, hints: dict | None = None) -> dict:
    """一份资料切出来的几段一次存进去(运营面板传的文件, deskcore/opsdoc.py): 一次读、一次写, 要么全存下、要么一段都没存。

    为什么不一段一段调 insert_context_part: 一段和最新那一版里的某段一字不差时它当重复直接回, 那一段在新开的一版里仍算
    「带过来的」(carried); 同一次的后几段放不下时先挤 carried, 就会把这一次已经收下的段挤掉。例: 上一版(整理好的)
    [A, B, C, D], 这一次切出 [A′, B, C, E], 一段一段存完是 [C, D, A′, E] —— B 丢了、过时的 D 留着。这里这一批的每一段都
    算这一次贴的(carried=False), 放不下只挤别的段: 上面的例子存下来是 [A′, B, C, E]。

    规矩(没提到的同 insert_context_part):
      · 每段去掉首尾空白, 空的跳过; 任一段超过 CONTEXT_PART_MAX_CHARS 整批不收; 批内一字不差的只留第一次出现的; 一段都
        不剩 → ContextInputError; 方向超长同 insert_context_part;
      · **全重复**: 最新那一版是攒着 / 整理中 / 整理好的, 这一批每一段都已经在里面(攒着的那一版只算这一次以前贴的, 不算
        从上一版带过来的), 而且没给方向或方向和那一版的一样 → 一个字不写, 回 duplicate;
      · 否则: 有攒着的那一版 → 那一版里和这一批不重样的段原样留着(carried 照旧), 后面接上这一批; 没有 → 开新的一版,
        最新那一版里和这一批不重样的段都算带过来的(carried), 后面接上这一批。放不下先挤最早带过来的; 这一批自己就放不下
        → ContextInputError(一行不写)。写库同 insert_context_part(比较并替换 / 撞唯一索引重读, 几次都撞上 ContextBusy)。

    回执只有数: ``{version, parts, total_chars, carried, status, duplicate, dropped}``, 写了的多一个 ``stored``(这一批存下的
    段数)。``status`` 是 queued(攒着, 等着整理) / building / ready(全重复、那一版已经在整理中 / 整理好了)。"""
    hints = hints if isinstance(hints, dict) and hints else None
    direction = (direction or "").strip()
    if isinstance(texts, str):
        texts = [texts]
    batch, seen = [], set()
    for i, raw in enumerate(texts or [], 1):
        text = (raw or "").strip()
        if not text:
            continue
        if len(text) > CONTEXT_PART_MAX_CHARS:
            raise ContextInputError(
                f"第 {i} 段 {len(text)} 字, 一段最多 {CONTEXT_PART_MAX_CHARS} 字。这一份一段都没存: 分成几段、每段不超过 "
                f"{CONTEXT_PART_MAX_CHARS} 字再存(一版最多 {CONTEXT_PARTS_MAX} 段)。")
        sha = _sha256(text)
        if sha not in seen:
            seen.add(sha)
            batch.append((sha, text))
    if not batch:
        raise ContextInputError("资料是空的, 没有存。")
    if len(direction) > CONTEXT_DIRECTION_MAX_CHARS:
        raise ContextInputError(f"策略方向 {len(direction)} 字, 最多 {CONTEXT_DIRECTION_MAX_CHARS} 字。这一份没存: "
                                "方向写短一点, 长的那部分当资料贴。")
    source = source if source in CONTEXT_SOURCES else "tool"
    shas = ",".join(sha[:8] for sha, _t in batch)
    for _attempt in range(CONTEXT_RETRIES):
        rows = _context_live_rows(sb, project_id)
        newest = rows[0] if rows else None
        old = _context_parts(newest)
        # 攒着的那一版里只是「带过来的」段不算这一批已经存下了(还会被后来贴的挤掉): 那时照常并进去, 把它们换成这一次的
        pending_now = bool(newest) and newest.get("status") == "pending"
        have = {m.get("sha") for m, _t in old if not (pending_now and m.get("carried"))}
        if (newest and newest.get("status") in ("pending", "building", "ready")
                and seen <= have
                and (not direction or direction == (newest.get("direction") or "").strip())):
            logger.info("context batch duplicate (project=%s version=%s parts=%d sha=%s)",
                        project_id, newest.get("version"), len(batch), shas)
            return {"version": newest.get("version"), "parts": len(old),
                    "total_chars": len(newest.get("materials") or ""),
                    "carried": sum(1 for m, _t in old if m.get("carried")),
                    "status": "queued" if newest.get("status") == "pending" else newest.get("status"),
                    "duplicate": True, "dropped": 0}
        at = now or datetime.now(timezone.utc)
        stamp = at.isoformat(timespec="seconds")
        mine = [({"sha": sha, "at": stamp, "src": source, "carried": False}, text) for sha, text in batch]
        pending = newest if newest and newest.get("status") == "pending" else None
        if pending:
            # 攒着的那一版里别的几次贴的段原样留着; 和这一批一样的那段换成这一批的(算这一次贴的, 挪到后面)
            before = [(m, t) for m, t in old if m.get("sha") not in seen] + mine
        else:
            before = [({**m, "carried": True}, t) for m, t in old if m.get("sha") not in seen] + mine
        entries = _context_fit(before)
        dropped = len(before) - len(entries)
        # 面板传的文件一次就是一整份, 马上整理; 这一版里还有对话 / CLI 刚贴的段就照旧等(后面可能还有一段)
        wait = any(m.get("src") != "ops" and not m.get("carried") for m, _t in entries)
        written = _context_write(sb, project_id, entries, pending=pending, newest=newest, direction=direction,
                                 hints=hints, at=at, wait=wait)
        if written is None:
            continue
        version, materials, parts = written
        carried = sum(1 for p in parts if p.get("carried"))
        logger.info("context batch stored (project=%s version=%s parts=%d/%d chars=%d total=%d dropped=%d sha=%s)",
                    project_id, version, len(batch), len(parts), sum(len(t) for _s, t in batch), len(materials),
                    dropped, shas)
        return {"version": version, "parts": len(parts), "total_chars": len(materials), "carried": carried,
                "status": "queued", "duplicate": False, "dropped": dropped, "stored": len(batch)}
    raise ContextBusy("这个项目同时有几次在存资料, 这一段没存上; 稍后原样再贴一次。")


def current_context(sb, project_id: str) -> dict:
    """这个项目现在的背景卡: ``{"ready": 最新的一版整理好的(不算退掉的) | None, "open": 攒着 / 整理中的那一版 | None,
    "failed": 比 ready 新的那一版失败的 | None}``。

    ``ready`` 单读一次(最新的那一行 ready): 后面再失败多少版都盖不住它。``ready`` 那一行**多带 ``materials``**(这一版的
    资料原文), 只给调用方核卡上的出处是不是资料原文(context.validate 的 ``materials``), 不进日志、不进回包、不进备忘;
    ``open`` / ``failed`` 只有 id / 版本 / 状态 / 卡 / 失败类别 / 时刻。异常原样上抛(缺表由调用方用 context_table_missing 认)。"""
    ready_rows = (sb.table(CONTEXT_TABLE).select(_CONTEXT_READ_COLS + ", materials")
                  .eq("project_id", project_id).eq("status", "ready")
                  .order("version", desc=True).limit(1).execute()).data or []
    ready = ready_rows[0] if ready_rows else None
    # 攒着 / 整理中的最多各一行(两条部分唯一索引), 而且总是最新的那几版(有攒着的那一版时新贴的都并进去, 不开新版)
    rows = list((sb.table(CONTEXT_TABLE).select(_CONTEXT_READ_COLS)
                 .eq("project_id", project_id).in_("status", ["pending", "building", "failed"])
                 .order("version", desc=True).limit(8).execute()).data or [])
    opened = next((r for r in rows if r.get("status") in CONTEXT_OPEN), None)
    floor = int((ready or {}).get("version") or 0)
    failed = next((r for r in rows if r.get("status") == "failed" and int(r.get("version") or 0) > floor), None)
    return {"ready": ready, "open": opened, "failed": failed}


def context_ready_exists(sb, project_id: str) -> bool:
    """这个项目有没有一版整理好的背景卡(``status = ready``; 退掉的、攒着的、整理中的、失败的都不算)。只取 ``id``、最多一行,
    不碰卡和资料。规定页顶上「多久没更新」那一行用(core._rules_page_card, docs/deskcore.md §3.54)。异常原样上抛(缺表由调用方
    用 context_table_missing 认)。"""
    rows = (sb.table(CONTEXT_TABLE).select("id").eq("project_id", project_id).eq("status", "ready")
            .limit(1).execute()).data or []
    return bool(rows)


def context_row(sb, project_id: str, version: int | None = None, *, with_materials: bool = False) -> dict | None:
    """一版(不给版本号就是最新的一版整理好的)。CONTEXT_SHOW_COLS, 不带资料原文; ``with_materials`` 才多带 ``materials``
    (context-show 拿它核出处, 不打印)。没有回 None。"""
    cols = CONTEXT_SHOW_COLS + (", materials" if with_materials else "")
    q = sb.table(CONTEXT_TABLE).select(cols).eq("project_id", project_id)
    q = q.eq("version", int(version)) if version is not None else q.eq("status", "ready")
    rows = (q.order("version", desc=True).limit(1).execute()).data or []
    return rows[0] if rows else None


def retire_context(sb, project_id: str, version: int, *, now: datetime | None = None) -> dict | None:
    """把一版改成 retired(退掉; 简报回到上一版整理好的)。比较并替换: 读到什么状态就只在还是那个状态时改。
    回 ``{"version", "was"}``; 没有这一版 / 已经退掉 / 刚被改了状态 → None。不删行(这张表不授 DELETE)。"""
    rows = (sb.table(CONTEXT_TABLE).select("id, version, status").eq("project_id", project_id)
            .eq("version", int(version)).limit(1).execute()).data or []
    if not rows or rows[0].get("status") == "retired":
        return None
    at = (now or datetime.now(timezone.utc)).isoformat()
    res = (sb.table(CONTEXT_TABLE).update({"status": "retired", "retired_at": at, "updated_at": at})
           .eq("id", rows[0]["id"]).eq("status", rows[0]["status"]).execute())
    if not (res.data or []):
        return None
    logger.info("context retired (project=%s version=%s was=%s)", project_id, version, rows[0]["status"])
    return {"version": int(version), "was": rows[0]["status"]}


def list_contexts(sb, project_id: str | None = None, *, limit: int = 200) -> list[dict]:
    """各版的清单(CONTEXT_LIST_COLS, 不带资料原文), 新的在前。``project_id`` 不给就是所有项目。"""
    q = sb.table(CONTEXT_TABLE).select(CONTEXT_LIST_COLS)
    if project_id:
        q = q.eq("project_id", project_id)
    return list((q.order("created_at", desc=True).limit(int(limit)).execute()).data or [])


def context_counts(sb) -> dict:
    """/health 和 CLI 用的计数: ``{"rows", "by_status": {状态: 行数}, "projects_ready": 有整理好的卡的项目数}``。只有数。"""
    rows = _paged(lambda lo, n: sb.table(CONTEXT_TABLE).select("project_id, status")
                  .order("created_at").range(lo, lo + n - 1), hard_cap=20000)
    by = {s: 0 for s in CONTEXT_STATUSES}
    for r in rows:
        if r.get("status") in by:
            by[r["status"]] += 1
    return {"rows": len(rows), "by_status": by,
            "projects_ready": len({r.get("project_id") for r in rows if r.get("status") == "ready"})}
