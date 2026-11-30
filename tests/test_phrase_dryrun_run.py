"""scripts/phrase_dryrun_run.py 的用例(W-62 ① 跑数脚本; 全合成样本, 不连库、不连网、不调模型)。

钉的几件: 取数 → 模块输入(每一种丢法都计数)、品类代号、品牌 / 产品叫法收全、按北京日切两批(④ 时间外回测)、
核验那批去掉和挑词那批同文的对、输出只有计数(按结构查)、说法和品类名只落在仓库外面、**不写库**(只发 GET、白名单
外的表 / 列 / 比较一律拒、脚本里没有写的调用和写库的依赖)、不接线。
合成的字都是随机拼的, 不是任何真实文本; 品牌、品类、产品名也都是编的。
"""

from __future__ import annotations

import ast
import json
import os
import random
import re
import stat
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests
from requests.adapters import HTTPAdapter

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "phrase_dryrun_run.py"
sys.path.insert(0, str(REPO / "scripts"))

import phrase_dryrun_run as run  # noqa: E402
from deskcore import phrase_dryrun as pd  # noqa: E402

CN = timezone(timedelta(hours=8))
_POOL = (
    "天地人和春夏秋冬山水花草风云日月星辰江河湖海东南西北上下左右大小多少长短高低远近新旧快慢冷热明暗轻重"
    "黑白红黄蓝绿金银铜铁木石土火光影声色香味甜苦酸辣早晚前后里外开关进出来去走跑看听说写读画唱跳"
)
TIC = "老实跟你讲"            # 编的口头禅: 稿里常有、发出去多被删
PRODUCT = "合成产品甲"        # 编的产品名: 也常被删, 但不能进清单
BRAND = "SYNTHBRAND"
CATS = {"TVP_A": "合成品类甲", "TVP_B": "合成品类乙", "TVP_C": None}


def _tv_time(day: date) -> str:
    """TV 的 publish_time: 北京那天的 0 点, 存成不带时区的 UTC 时间(前一天 16:00)。"""
    return (datetime(day.year, day.month, day.day) - timedelta(hours=8)).isoformat()


# ── 假的 PostgREST: 只会 GET, 按真接口解析 select / 过滤 / 排序 / limit ─────────────────────────────────────────

class _Resp:
    def __init__(self, status: int, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


def _parse_in(v: str) -> set[str]:
    assert v.startswith("(") and v.endswith(")")
    return {m.group(1).replace('\\"', '"').replace("\\\\", "\\") for m in re.finditer(r'"((?:[^"\\]|\\.)*)"', v[1:-1])}


class FakeSession:
    """按 PostgREST 的 GET 语义回假表。只有 ``get``; 记下每一次调用的方法和路径。"""

    def __init__(self, tables: dict[tuple[str, str], list[dict]]):
        self.tables = tables
        self.calls: list[tuple[str, str, str]] = []

    def get(self, url, params=None, headers=None, timeout=None):
        path = urlsplit(url).path
        schema = (headers or {}).get("Accept-Profile")
        table = path.rsplit("/", 1)[-1]
        self.calls.append(("GET", schema, path))
        rows = list(self.tables.get((schema, table), []))
        cols, order, limit = None, None, None
        for k, v in params or []:
            if k == "select":
                cols = v.split(",")
            elif k == "order":
                order = v.split(".")[0]
            elif k == "limit":
                limit = int(v)
            else:
                op, _, val = v.partition(".")
                if op == "eq":
                    rows = [r for r in rows if str(r.get(k)) == val]
                elif op == "gt":
                    rows = [r for r in rows if r.get(k) is not None and str(r.get(k)) > val]
                elif op == "in":
                    want = _parse_in(val)
                    rows = [r for r in rows if str(r.get(k)) in want]
                else:
                    raise AssertionError(f"假表不认 {op}")
        if order:
            rows.sort(key=lambda r: str(r.get(order)))
        if limit is not None:
            rows = rows[:limit]
        return _Resp(200, [{c: r.get(c) for c in cols} for r in rows])


def _rest(tables) -> tuple[run.ReadOnlyRest, FakeSession]:
    s = FakeSession(tables)
    return run.ReadOnlyRest("https://synthetic.invalid", "synthetic-key", session=s), s


# ── 合成数据 ───────────────────────────────────────────────────────────────────────────────────────

def _sent(rng: random.Random) -> str:
    return "".join(rng.choice(_POOL) for _ in range(rng.randint(12, 20)))


def _synthetic_tables(seed: int = 7, *, days: int = 40, per_day: int = 3, start: date = date(2026, 10, 1)):
    """每天 per_day 篇, 品类 A / B 轮着来, 偶尔一篇没品类(TVP_C)。带口头禅或产品名的句子大多被整句重写, 别的少改。"""
    rng = random.Random(seed)
    diffs, versions, notes, links = [], [], [], []
    k = 0
    for d in range(days):
        day = start + timedelta(days=d)
        for _ in range(per_day):
            k += 1
            tvp = "TVP_C" if k % 17 == 0 else ("TVP_A" if k % 2 else "TVP_B")
            draft, pub = [], []
            for _ in range(6):
                sent = _sent(rng)
                r = rng.random()
                special = TIC if r < 0.3 else PRODUCT if r < 0.45 else None
                if special:
                    pos = rng.randint(0, len(sent))
                    sent = sent[:pos] + special + sent[pos:]
                draft.append(sent)
                rewrite = rng.random() < (0.85 if special else 0.15)
                pub.append(_sent(rng) if rewrite else sent)
            nid, vid = f"note{k:04d}", f"ver{k:04d}"
            diffs.append({"note_id": nid, "tv_project_id": tvp, "project_id": "awp1", "version_id": vid, "diff_rev": 2})
            versions.append({"id": vid, "body": "。".join(draft) + "。\n#合成话题", "created_at": _tv_time(day)})
            notes.append({"note_id": nid, "project_id": tvp, "publish_time": _tv_time(day), "title": "",
                          "body": "。".join(pub) + "。 #合成话题", "raw_content": None})
            links.append({"note_id": nid, "lag_days": 0})
    return {
        ("autowriter", "tv_edit_diffs"): diffs,
        ("autowriter", "versions"): versions,
        ("truth_vault", "notes"): notes,
        ("autowriter", "tv_note_links"): links,
        ("autowriter", "projects"): [
            {"id": "awp1", "name": "合成项目一", "brand": BRAND,
             "default_params": json.dumps({"isolation_terms": ["编造竞品丙"],
                                           "delivery": {"layout": "blocks", "comments": {
                                               "min": 2, "max": 3, "label_reader": "读者：", "label_author": "作者：",
                                               "must_mention_any": ["合成昵称"]}}})},
            {"id": "awp2", "name": "无品牌合成项目", "brand": None, "default_params": None},
            # 模板校验不过(缺 layout): must_mention_any 照样捞
            {"id": "awp3", "name": "坏模板合成项目", "brand": "BADTPLSYN",
             "default_params": {"delivery": {"comments": {"must_mention_any": ["坏模板昵称", 3]}}}},
        ],
        ("truth_vault", "projects"): [
            {"project_id": p, "brand": BRAND if p == "TVP_A" else "OTHERSYN", "product": PRODUCT if p == "TVP_A" else "乙号合成品",
             "category": c} for p, c in CATS.items()
        ],
    }


def _source(tables) -> run.Source:
    rest, _ = _rest(tables)
    return run.load_source(rest)


# ── 取数 → 模块输入 ────────────────────────────────────────────────────────────────────────────────

def test_build_pairs_maps_rows_and_counts_every_drop():
    t = _synthetic_tables(days=2, per_day=3)
    diffs = t[("autowriter", "tv_edit_diffs")]
    diffs.append(dict(diffs[0]))                                                    # 同一篇帖出现两次
    diffs.append({**diffs[1], "note_id": "note9001", "version_id": "ver_missing"})   # 版本没读到
    t[("truth_vault", "notes")].append({**t[("truth_vault", "notes")][1], "note_id": "note9001"})
    diffs.append({**diffs[1], "note_id": "note9002", "version_id": "ver0002"})       # 笔记没读到
    t[("autowriter", "versions")].append({"id": "ver9003", "body": "#只有话题", "created_at": None})
    diffs.append({**diffs[1], "note_id": "note9003", "version_id": "ver9003"})       # 稿是空的
    t[("truth_vault", "notes")].append({**t[("truth_vault", "notes")][1], "note_id": "note9003"})
    diffs.append({**diffs[1], "note_id": "note9004", "version_id": "ver0003"})       # 帖是空的
    t[("truth_vault", "notes")].append({**t[("truth_vault", "notes")][1], "note_id": "note9004", "body": "#只有话题"})
    diffs.append({**diffs[2], "note_id": "note9005", "tv_project_id": "TVP_C"})      # 没品类、没对照行
    t[("truth_vault", "notes")].append({**t[("truth_vault", "notes")][2], "note_id": "note9005"})
    diffs.append({**diffs[0], "note_id": "note9006", "diff_rev": 0})                 # 旧口径: 根本不读

    pairs, stats, codes = run.build_pairs(_source(t))
    assert stats["diff_rows"] == 6 + 6                     # diff_rev=0 那行没读进来
    assert stats["duplicate_note"] == 1
    assert stats["missing_version"] == 1
    assert stats["missing_note"] == 1
    assert stats["empty_draft"] == 1
    assert stats["empty_published"] == 1
    assert stats["no_category"] == 1
    assert stats["no_link_row"] == 1
    assert stats["pairs"] == len(pairs) == 6 + 1
    assert sorted(codes.values()) == ["合成品类乙", "合成品类甲"]

    first = pairs[0]
    assert set(first) == {"category", "draft_body", "published_body", "publish_time", "lag_days"}
    assert re.fullmatch(r"CAT_[0-9A-F]{6}", first["category"])
    assert codes[first["category"]] == "合成品类甲"
    assert first["draft_body"].endswith("#合成话题")              # 稿原样交下去(模块自己剥话题)
    assert "#" not in first["published_body"]                     # 帖走 tvlink.Note: 剥了话题
    assert first["publish_time"] == datetime(2026, 10, 1, tzinfo=CN)   # 北京 10-01 的 0 点
    assert first["lag_days"] == 0
    assert [p for p in pairs if p["category"] is None][0].get("lag_days", "absent") == "absent"


def test_category_code_is_stable_and_does_not_carry_the_name():
    a = run.category_code("合成品类甲")
    assert a == run.category_code("合成品类甲") != run.category_code("合成品类乙")
    assert re.fullmatch(r"CAT_[0-9A-F]{6}", a)


def test_exclude_terms_cover_brand_product_mentions_isolation_and_unbranded_names():
    t = _synthetic_tables(days=1)
    terms = run.exclude_terms(t[("autowriter", "projects")], t[("truth_vault", "projects")])
    low = {x.casefold() for x in terms}
    for want in (BRAND, "OTHERSYN", PRODUCT, "乙号合成品", "合成昵称", "编造竞品丙", "合成项目一", "无品牌合成项目",
                 "BADTPLSYN", "坏模板昵称"):
        assert want.casefold() in low, want
    # 模板写坏了不报错, 只是少几个叫法
    bad = [{"id": "x", "name": "坏模板合成", "brand": "BADTPL", "default_params": "{not json"}]
    assert "BADTPL" in run.exclude_terms(bad, [])


# ── 按北京日切两批(W-62 ④) ──────────────────────────────────────────────────────────────────────────

def _pairs_on(days: list[date | None]) -> list[dict]:
    out = []
    for i, d in enumerate(days):
        out.append({"category": "CAT_000001", "draft_body": f"合成稿第{i}篇的一句正文内容。",
                    "published_body": f"合成帖第{i}篇的一句正文内容。",
                    "publish_time": None if d is None else datetime.fromisoformat(_tv_time(d)).replace(tzinfo=timezone.utc)})
    return out


def test_split_by_beijing_day_with_gap_and_outer_bounds():
    days = [date(2026, 10, d) for d in range(1, 21)] + [None]
    w = run.Windows(select_from=run.parse_day("2026-10-03"), select_until=run.parse_day("2026-10-08"),
                    verify_from=run.parse_day("2026-10-11"), verify_until=run.parse_day("2026-10-18"))
    select, verify, stats = run.split_pairs(_pairs_on(days), w)
    # 10-01、10-02 在挑词那批之前; 10-03..10-07 挑词; 10-08..10-10 空着; 10-11..10-17 核验; 10-18 起在核验之后
    assert stats["before_select"] == 2
    assert stats["select"] == len(select) == 5
    assert stats["gap"] == 3
    assert stats["verify"] == len(verify) == 7
    assert stats["after_verify"] == 3
    assert stats["without_time"] == 1
    assert max(p["publish_time"] for p in select) < min(p["publish_time"] for p in verify)
    # 北京 10-08 那天发的(存成 10-07 16:00 UTC)不进挑词那批: 日子按北京日历日切, 不按 UTC 日期
    assert all(p["publish_time"] < run.parse_day("2026-10-08") for p in select)


def test_split_one_date_means_back_to_back_windows_and_overlap_is_refused():
    days = [date(2026, 10, d) for d in range(1, 11)]
    s1, v1, _ = run.split_pairs(_pairs_on(days), run.Windows(select_until=run.parse_day("2026-10-06")))
    s2, v2, _ = run.split_pairs(_pairs_on(days), run.Windows(verify_from=run.parse_day("2026-10-06")))
    assert (len(s1), len(v1)) == (len(s2), len(v2)) == (5, 5)
    with pytest.raises(ValueError):
        run.Windows(select_until=run.parse_day("2026-10-06"), verify_from=run.parse_day("2026-10-05")).resolved()
    with pytest.raises(ValueError):
        run.Windows(select_from=run.parse_day("2026-10-02")).resolved()     # 只给外沿不给切点
    with pytest.raises(ValueError):
        run.parse_day("10/06")


def test_auto_split_is_the_module_half_split():
    days = [date(2026, 10, d) for d in range(1, 11)]
    select, verify, stats = run.split_pairs(_pairs_on(days), run.Windows())
    assert (len(select), len(verify)) == (5, 5)
    assert stats["auto_cutoff"] == pd.split_pairs_by_time(_pairs_on(days)).cutoff.isoformat()


def test_verify_pairs_reusing_select_text_are_dropped_so_the_module_does_not_refuse():
    pairs = _pairs_on([date(2026, 10, d) for d in range(1, 11)])
    pairs[8] = {**pairs[8], "draft_body": pairs[1]["draft_body"]}         # 同一篇稿对上了两篇帖, 一早一晚
    pairs[9] = {**pairs[9], "published_body": pairs[2]["draft_body"]}     # 帖和挑词那批的稿同文也算
    w = run.Windows(select_until=run.parse_day("2026-10-06"))
    select, verify, stats = run.split_pairs(pairs, w)
    assert stats["verify_reused_text"] == 2
    assert len(verify) == 3
    cands = pd.select_candidate_phrases(select)
    pd.evaluate_phrase_edits(verify, cands)                                 # 不抛 SplitViolation
    with pytest.raises(pd.SplitViolation):                                  # 不去掉就会被模块拒
        pd.evaluate_phrase_edits([p for p in pairs if p["publish_time"] >= w.resolved().verify_from], cands)


# ── 端到端: 只有计数、说法和品类名只在仓库外面 ─────────────────────────────────────────────────────────

def _main(tmp_path, tables, *extra) -> tuple[int, dict, FakeSession, Path]:
    rest, sess = _rest(tables)
    out = tmp_path / "out"
    code = run.main(["--select-until", "2026-10-21", "--verify-from", "2026-10-21", "--out-dir", str(out), *extra],
                    rest=rest)
    reports = sorted(out.glob("report-*.json"))
    return code, json.loads(reports[-1].read_text(encoding="utf-8")) if reports else {}, sess, out


def test_end_to_end_prints_counts_only_and_keeps_names_out_of_the_report(tmp_path, capsys):
    tables = _synthetic_tables()
    code, report, sess, out = _main(tmp_path, tables)
    assert code == 0
    stdout = capsys.readouterr().out
    assert json.loads(stdout) == report
    assert stdout.isascii()
    for secret in (TIC, PRODUCT, BRAND, "OTHERSYN", "合成品类甲", "合成项目一", "编造竞品丙", "note0001", "ver0001", "awp1"):
        assert secret not in stdout
    run.check_report_shape(report)
    assert report["runner_rev"] == run.RUNNER_REV and report["smoke"] is False
    assert report["source"]["diff_rows"] == 120 and report["build"]["pairs"] == 120
    assert set(report["build"]) == set(run.BUILD_COUNTS) and report["build"]["missing_note"] == 0
    assert report["split"]["select"] + report["split"]["verify"] + report["split"]["without_time"] == 120
    assert report["windows"]["mode"] == "dates"
    d = report["dryrun"]
    assert d["dryrun_rev"] == pd.DRYRUN_REV and d["candidate_source"] == "selected"
    assert d["selection_pairs"] == report["split"]["select"]
    assert d["phrase_count"] >= 1
    assert set(d["categories"]) == {c for c in report["categories"] if c != "NO_CATEGORY"}
    # 品类代号 → 品类名只在 --out-dir 里, 权限 600; 没要说法就不写说法
    cat_file = next(out.glob("categories-*.json"))
    assert set(json.loads(cat_file.read_text(encoding="utf-8")).values()) == {"合成品类甲", "合成品类乙"}
    assert stat.S_IMODE(cat_file.stat().st_mode) == 0o600
    assert list(out.glob("phrases-*.json")) == []


def test_write_phrases_goes_to_a_private_file_and_product_names_stay_out(tmp_path, capsys):
    code, report, _, out = _main(tmp_path, _synthetic_tables(), "--write-phrases")
    assert code == 0
    f = next(out.glob("phrases-*.json"))
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    phrases = json.loads(f.read_text(encoding="utf-8"))["phrases"]
    assert len(phrases) == report["dryrun"]["phrase_count"]
    assert any(p in TIC for p in phrases)                       # 口头禅(或它的一段)挑出来了
    assert not any(set(p) & set(PRODUCT) and len(set(p) & set(PRODUCT)) >= 2 for p in phrases)   # 产品名没进
    assert TIC not in capsys.readouterr().out


def test_sample_is_labelled_smoke_and_limits_what_is_read(tmp_path):
    code, report, sess, _ = _main(tmp_path, _synthetic_tables(), "--sample", "5")
    assert code == 0
    assert report["smoke"] is True and report["label"] == run.LABEL_SMOKE and report["sample_limit"] == 5
    assert report["source"]["diff_rows"] == 5 and report["source"]["notes_found"] == 5


def test_out_dir_inside_a_git_repo_is_refused(tmp_path):
    rest, sess = _rest(_synthetic_tables(days=1))
    assert run.main(["--out-dir", str(REPO / "w62-out-should-not-exist")], rest=rest) == 2
    assert not (REPO / "w62-out-should-not-exist").exists()
    assert sess.calls == []                                     # 参数不对就不读库
    repo = tmp_path / "somerepo"
    (repo / ".git").mkdir(parents=True)
    assert run.main(["--out-dir", str(repo / "sub" / "out")], rest=rest) == 2


def test_missing_credentials_exit_3_without_reading(monkeypatch, tmp_path):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    assert run.main(["--out-dir", str(tmp_path / "o")]) == 3


def test_split_violation_exits_4_with_no_reading(tmp_path, monkeypatch):
    def _refuse(*a, **k):
        raise pd.SplitViolation("合成")
    monkeypatch.setattr(run.pd, "evaluate_phrase_edits", _refuse)
    code, report, _, _ = _main(tmp_path, _synthetic_tables(days=6))
    assert code == 4 and report["error"] == "split_violation" and "dryrun" not in report


@pytest.mark.parametrize("leak", ["合成的原文一句", "SYNTHBRAND synthetic sentence"])
def test_main_prints_and_writes_nothing_when_the_report_carries_free_text(leak, tmp_path, capsys, monkeypatch):
    """报告里混进一个不认识的字符串(哪天有人往报告里加了一列原文; 英文的也算): main 不打印、不落盘, 直接停。"""
    def _leaky(rest, windows, *, sample=None, clock=None):
        return {"runner_rev": run.RUNNER_REV, "oops": leak}, None, {}, []
    monkeypatch.setattr(run, "run", _leaky)
    rest, _ = _rest({})
    out = tmp_path / "out"
    with pytest.raises(RuntimeError):
        run.main(["--out-dir", str(out)], rest=rest)
    assert capsys.readouterr().out == ""
    assert not out.exists() or list(out.iterdir()) == []


def test_report_shape_check_rejects_any_free_text():
    run.check_report_shape({"a_b": [1, 2.5, None, True], "CAT_ABC123": {"x": "2026-10-01T00:00:00+08:00"},
                            "label": run.LABEL_RUN})
    for bad in ({"a": "合成句子"}, {"a": "SYNTHBRAND"}, {"Bad Key": 1}, {"合成": 1}, {"a": {"b": ["x y"]}},
                {"a": object()}):
        with pytest.raises(RuntimeError):
            run.check_report_shape(bad)


# ── 不写库 ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def test_get_only_session_refuses_every_other_method_before_the_network(method, monkeypatch):
    def _no_network(*a, **k):
        raise AssertionError("到了真正发请求那一步")
    monkeypatch.setattr(HTTPAdapter, "send", _no_network)
    s = run.get_only_session()
    assert all(isinstance(a, run.GetOnlyAdapter) for a in s.adapters.values())
    with pytest.raises(run.WriteAttempt):
        s.request(method, "https://synthetic.invalid/rest/v1/tv_edit_diffs", json={"x": 1})
    with pytest.raises(run.WriteAttempt):
        s.request(method, "http://synthetic.invalid/rest/v1/rpc/anything")


def test_get_only_session_lets_get_through(monkeypatch):
    sent = []

    def _fake_send(self, request, *a, **k):
        sent.append(request.method)
        r = requests.Response()
        r.status_code, r._content, r.url = 200, b"[]", request.url
        return r
    monkeypatch.setattr(HTTPAdapter, "send", _fake_send)
    assert run.get_only_session().get("https://synthetic.invalid/rest/v1/x").json() == []
    assert sent == ["GET"]


def test_read_only_rest_refuses_tables_columns_and_operators_outside_the_allowlist():
    rest, sess = _rest({})
    for schema, table in (("autowriter", "batches"), ("autowriter", "rpc/deskcore_tv_notes"),
                          ("truth_vault", "tv_edit_diffs"), ("public", "versions")):
        with pytest.raises(run.WriteAttempt):
            rest.select(schema, table)
    with pytest.raises(run.WriteAttempt):
        rest.select("autowriter", "versions", filters=[("feedback", "eq", "x")])       # 列不在白名单
    for op in ("like", "is", "neq", "cs", "gte", "lt"):
        with pytest.raises(run.WriteAttempt):
            rest.select("autowriter", "versions", filters=[("id", op, "x")])
    with pytest.raises(run.WriteAttempt):
        rest.select("autowriter", "versions", order="embedding")
    assert sess.calls == []


def test_read_only_rest_has_no_write_surface():
    for name in ("insert", "update", "upsert", "delete", "rpc", "post", "put", "patch", "execute", "table",
                 "schema", "from_", "storage", "auth", "functions"):
        assert not hasattr(run.ReadOnlyRest, name), name
    assert set(run.READS) == {("autowriter", "tv_edit_diffs"), ("autowriter", "versions"), ("autowriter", "tv_note_links"),
                              ("autowriter", "projects"), ("truth_vault", "notes"), ("truth_vault", "projects")}


def test_a_whole_run_only_issues_gets_on_allowlisted_tables(tmp_path):
    _, _, sess, _ = _main(tmp_path, _synthetic_tables(days=10))
    assert {m for m, _, _ in sess.calls} == {"GET"}
    allowed = {f"/rest/v1/{t}" for _, t in run.READS}
    assert {p for _, _, p in sess.calls} <= allowed
    assert all(s in ("autowriter", "truth_vault") for _, s, _ in sess.calls)
    assert not any("rpc" in p for _, _, p in sess.calls)


def test_read_error_message_carries_no_url_params_or_body():
    class _Err(FakeSession):
        def get(self, url, params=None, headers=None, timeout=None):
            return _Resp(400, {"code": "42501", "message": "合成的出错原文 note0001", "details": "x", "hint": None})
    rest = run.ReadOnlyRest("https://synthetic.invalid", "synthetic-key", session=_Err({}))
    with pytest.raises(run.ReadError) as ei:
        rest.select("truth_vault", "notes", filters=[("note_id", "in", ["note0001"])])
    msg = str(ei.value)
    assert "HTTP 400" in msg and "42501" in msg
    for leak in ("合成的出错原文", "note0001", "synthetic.invalid", "synthetic-key", "rest/v1"):
        assert leak not in msg


def test_in_filter_quotes_values():
    rest, sess = _rest({("autowriter", "tv_note_links"): [{"note_id": 'a,"b)', "lag_days": 1}, {"note_id": "c", "lag_days": 2}]})
    rows = rest.select("autowriter", "tv_note_links", filters=[("note_id", "in", ['a,"b)'])])
    assert rows == [{"note_id": 'a,"b)', "lag_days": 1}]


def test_paging_reads_everything_and_cap_stops_early(monkeypatch):
    monkeypatch.setattr(run, "PAGE", 3)
    rows = [{"note_id": f"n{i:02d}", "tv_project_id": "T", "project_id": "p", "version_id": "v", "diff_rev": 2}
            for i in range(10)]
    rest, sess = _rest({("autowriter", "tv_edit_diffs"): rows})
    assert len(run.read_all(rest, "autowriter", "tv_edit_diffs", "note_id")) == 10
    assert len(sess.calls) == 4
    rest2, sess2 = _rest({("autowriter", "tv_edit_diffs"): rows})
    assert [r["note_id"] for r in run.read_all(rest2, "autowriter", "tv_edit_diffs", "note_id", cap=4)] == ["n00", "n01", "n02", "n03"]


def test_script_has_no_write_calls_and_no_db_or_llm_dependencies():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    banned_mods = {"supabase", "postgrest", "db", "config", "psycopg", "psycopg2", "httpx", "anthropic", "openai",
                   "google", "worker", "generator"}
    banned_from = {"deskcore.store", "deskcore.core", "deskcore.tools", "deskcore.app", "deskcore.cli"}
    banned_attrs = {"post", "put", "patch", "delete", "insert", "upsert", "update", "rpc", "request", "execute",
                    "executemany", "commit", "table", "from_"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert a.name.split(".")[0] not in banned_mods, a.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert mod.split(".")[0] not in banned_mods, mod
            assert mod not in banned_from, mod
            if mod == "deskcore":
                assert not {a.name for a in node.names} & {"store", "core", "tools", "app", "cli"}
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "insert" and ast.unparse(node.func.value) == "sys.path":
                continue                                        # 只有把仓库根放进 import 路径那一处
            assert node.func.attr not in banned_attrs, ast.unparse(node.func)
    assert "GetOnlyAdapter()" in SCRIPT.read_text(encoding="utf-8")


# ── 不接线 ─────────────────────────────────────────────────────────────────────────────────────────

def test_runner_is_not_wired_anywhere():
    """跑数脚本只在本机手动跑: 部署的服务、CLI、MCP 工具、定时任务、workflow、写手的 skill 都不引用它。"""
    me = Path(__file__).resolve()
    files = list(REPO.glob("*.py")) + list((REPO / "deskcore").rglob("*.py")) + list((REPO / "scripts").rglob("*.py"))
    files += list((REPO / "tests").glob("*.py")) + list((REPO / "deskcore").glob("*.json"))
    files += list((REPO / ".github").rglob("*.yml")) + list((REPO / "skills").rglob("*"))
    files += [REPO / "Procfile", REPO / "deskcore" / "protocol.md"]
    hits = [str(f.relative_to(REPO)) for f in files
            # 模块的说明里点了一句它的名字、模块的测试把它列在白名单里: 都不是引用
            if f.is_file() and f.resolve() not in (me, SCRIPT.resolve(), (REPO / "tests" / "test_phrase_dryrun.py").resolve(),
                                                   (REPO / "deskcore" / "phrase_dryrun.py").resolve())
            and "phrase_dryrun_run" in f.read_text(encoding="utf-8", errors="ignore")]
    assert hits == []
    assert SCRIPT.parent.name == "scripts" and not (REPO / "deskcore" / "phrase_dryrun_run.py").exists()
