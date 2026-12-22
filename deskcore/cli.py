"""deskcore/cli.py — 本地 CLI, 与 HTTP/MCP 共用同一个 core。

用法:
  python -m deskcore.cli selftest                 ← 不连库不联网, 验查重/发牌/词表
  python -m deskcore.cli health
  python -m deskcore.cli doctor [--project <uuid>]  ← 上线前必跑: 库跑到第几个迁移了
  python -m deskcore.cli projects --user <uuid>
  python -m deskcore.cli open  --project <uuid> --user <uuid> [--tactic ...]
  python -m deskcore.cli draw  --project <uuid> --user <uuid> -n 20 [--block]
  python -m deskcore.cli check --project <uuid> --user <uuid> --file drafts.json
  python -m deskcore.cli backfill --project <uuid>   ← 部署时必跑一次
  python -m deskcore.cli recompute-fingerprints --project <uuid>
                                                    ← 只在改了 normalize 之后跑
  python -m deskcore.cli reembed-rules --user <uuid> ← 给规则补向量(见 main() 里那段)
  python -m deskcore.cli sync-skill [--check]      ← 改了 protocol.md 之后跑: 把正文
                                                    接进 skills/…/SKILL.md(不连库)
  python -m deskcore.cli ingest --project <uuid> --user <uuid> --xlsx 表.xlsx [--dry-run]
  python -m deskcore.cli tv-map add --tv-project SPX_phase1 --project <uuid> --ingest-target
  python -m deskcore.cli delivery-format --project <uuid> (--show | --set 模板.json | --clear)
                                                    ← 项目的交付版式模板(score_drafts 按它拼交付稿)
  python -m deskcore.cli export-target --project <uuid> (--show | --set <飞书表链接> --content-column <列名> | --clear)
                                                    ← 项目导出到哪张飞书表(export_to_feishu 用; --show 时表标识打码)
  python -m deskcore.cli export-audit                 ← 只读巡检(0 元): 未配飞书导出目标的活跃项目 + 钥匙短指纹/撰稿人名字
                                                      (表标识只打前 4 位; 绝不打印原始 key)
  python -m deskcore.cli project-archive --project <uuid> [--unarchive]
                                                    ← 把不用的项目标成归档(list_projects 默认不列,
                                                      跨项目检查不拿它比; open_project 照开)
  python -m deskcore.cli compile-rules (--project <uuid> | --all) [--force] [--dry-run]
                                                    ← 把规则交给 Jev 编成写后检查, 结果缓存进
                                                      rule_compiles(check_rules 用; 后台也会自己补编)
  python -m deskcore.cli angle-prior --project <uuid> [--backtest] [--cells cells.json --mix mix.json] [--json]
                                                    ← 发牌 v2 的先验(只读): 项目的 π 表 / 上线前的回测闸
  python -m deskcore.cli angle-sim --project <uuid|TV 项目号> --days 28 --per-day 5|10 [--seeds 5] [--profile p.json]
                                                    ← 发牌 v2 的模拟(假台账, 不写库): 5 张/天判上线闸, 10 张/天只报数;
                                                      TV 项目号 / --profile 不连库(用 vendored 快照 / 给的 Profile)
  python -m deskcore.cli draw-report --days 28 [--project <uuid>] [--json]
                                                    ← 发牌 v2 的读数(只读): 来源 × 项目 × 周的 M1/M2/M3/D1/M5/M6、
                                                      MH 比较、配额内均匀乱抽和杠杆提升(都只用试新牌)、健康指标
  python -m deskcore.cli lesson-exposure --days 90 [--since YYYY-MM-DD --until YYYY-MM-DD] [--project <uuid>]
                                        [--stages <本地名单.json>] [--json]
                                                    ← 经验卡曝光(只读), 末尾一段「W-62 两组」(北京日一天一行, 只有计数;
                                                      --since / --until 是北京日, 两头都含, 给了就不看 --days;
                                                      --stages 是 12-14 那一份项目阶段名单, 给了才按阶段分层)
  python -m deskcore.cli tv-sync --all [--dry-run] [--write-tv] [--gate-all]
                                                    ← TV 的笔记按内容对到写作台的版本,
                                                      对不上的补进指纹库(每天跑一次); --all 跑完
                                                      顺手补缺的标题向量(每晚最多 200 行)。最后一步是
                                                      回流闸(每篇已发的帖记来源和结论, 要 migrations/020)
                                                    ← 把已发出去、没走 commit 的稿子
                                                      从飞书表补进指纹库(不过闸)
  python -m deskcore.cli context-submit --project <uuid> --file 资料.txt [--direction-file 方向.txt]
                                                    ← 项目背景卡: 存一份资料(文件不许在任何 git 工作树里),
                                                      等三省六部整理; 只打印段数和字数
  python -m deskcore.cli context-show --project <uuid> [--version N] [--level full|compact|show] [--json]
  python -m deskcore.cli context-list [--project <uuid>]     ← 各版的状态、版本、建议的品类(没有资料的字)
  python -m deskcore.cli context-retire --project <uuid> --version N
                                                    ← 退掉一版(简报回到上一版整理好的; 不删)
  python -m deskcore.cli knowledge-check --file 知识包.md      ← 行业知识库: 只检查文件写得对不对(不连库)
  python -m deskcore.cli knowledge-import --file 知识包.md [--dry-run] [--by 名字]   ← 批量导入; 日常在运营面板「行业知识」页上改
                                                    ← 导入(全部合格才写; 文件不许在 git 工作树里; 只有「已核」的给写手)
  python -m deskcore.cli knowledge-export --pack <代号> > ~/知识包.md   ← 导出成模板文本, 改完再导入
  python -m deskcore.cli knowledge-list [--pack <代号>]                ← 各包按状态、类型的条数
  python -m deskcore.cli knowledge-subscribe --project <uuid> --pack <代号> [--off]   ← 项目订 / 退一个包
  python -m deskcore.cli knowledge-retire --pack <代号> --key <条目 key>              ← 退掉一条(不删)
  python -m deskcore.cli tv-sync --all --rescore-misses [--rescore-days 60] [--dry-run]
                                                    ← 一次性: 给对不上的旧对照补 score(只写这一列, 不同步)

⚠️ ``--user`` 从可选变成必填(审计 COR-015): 归属校验在 core 层, CLI 与 MCP 走
同一个函数, 不带身份的调用现在一律被拒。传的是 ``projects.owner_id`` 里【已有的】
那个 UUID —— 与 DESKCORE_KEYS 里配的是同一个, 别新造。
backfill / reembed 没有 ``--user``: 见 main() 里那段说明。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _sync_skill(*, check: bool) -> int:
    """把 protocol.md 全文接进技能文件; ``check`` 只比对不写。不连库。"""
    from . import tools as T
    state = T.skill_sync_state()
    if check:
        mark = "一致" if state["in_sync"] else "不一致"
        print(f"skill 里的协议 {state['skill_version']} / protocol.md {state['protocol_version']}"
              f" → {mark}")
        if not state["in_sync"]:
            print("  → 跑 `python -m deskcore.cli sync-skill` 重新生成, 然后一起提交。")
        return 0 if state["in_sync"] else 1
    body, digest = T.protocol_text()
    current = T.SKILL_PATH.read_text(encoding="utf-8")
    T.SKILL_PATH.write_text(T.render_skill(current, body, digest), encoding="utf-8")
    print(f"已写入 {T.SKILL_PATH} (protocol_version {digest}, {len(body)} 字符)。"
          "记得让运营重新导入一次 skill。")
    return 0


# ══════════════════════════════════════════════════════════════════════
# selftest —— 不连库、不联网, 只用标准库
#
# 查重与发牌是 deskcore 的两条命脉, 它们的回归必须在最便宜的环境里就能跑,
# 不能被 supabase / anthropic / mcp SDK 的安装问题挡住。所以这里用假 client,
# 且只 import deskcore 自己的纯模块。
# ══════════════════════════════════════════════════════════════════════

class _FakeSB:
    """只实现 store.fingerprints 用到的链式调用。"""

    def __init__(self, rows):
        self._rows = rows

    def table(self, name):
        self._name = name
        return self

    def select(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def order(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    def execute(self):
        class R:
            pass
        r = R()
        r.data = self._rows if self._name == "draft_fingerprints" else []
        return r


def selftest() -> int:
    """验四件事: 精确撞开头能拦、换皮改写能拦、正常变体不误伤、词表副本没被手改。"""
    from . import fingerprint as fp
    from . import vocab

    ok = True

    # ── 1. vendor 的词表副本完整性 ──
    v_ok, v_note = vocab.vendor_checksum_ok()
    print(f"vendored vocab: {'OK' if v_ok else 'FAIL'} ({v_note})")
    if not v_ok:
        print("  ✗ 词表副本被手改过。改词表要走上游 TV + 重新 vendor,"
              " 见 deskcore/vendor/README.md")
        ok = False
    if set(vocab.LEVER_TO_VALENCE) != set(vocab.EMOTIONAL_LEVERS):
        print("  ✗ lever→valence 派生表没覆盖全部 lever")
        ok = False
    if vocab.normalize_trends(["通用", "当代流行词"]) != ["通用"]:
        print("  ✗ 「通用」排他规则失效")
        ok = False

    # ── 2. 查重 ──
    # core 会 import db/dedup/memory(要装依赖); selftest 要能在裸环境跑,
    # 所以这里只测 verdict + fingerprint 这两块纯逻辑, 用手搭的历史池。
    hist_body = ("上周去闺蜜家看到她桌上放了一盒这个，随手拍了张照。\n"
                 "回来自己也买了一盒，用到现在大概两周。")
    hist_grams = set(fp.ngram_hashes(hist_body))
    hist_open = fp.opening_hash(hist_body)

    cases = [
        ("开头精确撞车(标题完全不同)",
         "完全不同的标题在这里", hist_body + "\n后面接了别的内容。", "reject"),
        ("换皮改写(标题也换了)",
         "另一个标题",
         "上周去闺蜜家看到她桌上放了一盒这个，随手拍了张照片。\n"
         "回来自己也买了一盒，用到现在差不多两周。", "reject"),
        ("真正不同的稿子",
         "加班到十点，回家路上买了这个",
         "地铁末班车上刷手机，看到有人在讨论换季干燥。\n"
         "第二天下班顺路去店里拿了一支。", "pass"),
    ]

    print("\n查重自测（无 embedding，纯确定性信号）:")
    from .fingerprint import verdict
    for label, title, body, expect in cases:
        exact = fp.opening_hash(body) == hist_open
        j = fp.jaccard(set(fp.ngram_hashes(body)), hist_grams)
        status, reason = verdict(0.0, exact, j)   # title_sim=0 模拟 embedding 不可用
        mark = "ok" if (status == expect or (expect == "reject" and status != "pass")) else "FAIL"
        if mark == "FAIL":
            ok = False
        print(f"  [{status:6s}] {label:22s} opening_exact={str(exact):5s} "
              f"ngram={j:.3f}  → 期望 {expect}  {mark}"
              + (f"\n           ↳ {reason}" if reason else ""))

    # ── 2b. n-gram 截断必须内容稳定 (codex P1 回归) ──
    # 按名次均匀采样(step=len/cap 取第 i*step 个)不是内容稳定的: 一个字的增删
    # 会改变整张排序表的名次, 两篇几乎相同的长文可能采出完全不同的子集,
    # Jaccard 掉到连 warn 线都够不上, 直接从硬闸溜过去。
    # bottom-k(取全局最小的 cap 个 hash)稳定, 因为某个 gram 在不在结果里只取决于
    # 它自己的 hash 值与第 k 小值的关系, 与文本长度、其它 gram 的名次无关。
    import random as _rnd
    _r = _rnd.Random(7)
    _pool = "的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会可主发年动同工也能下过子说产种面而方后多定行学法所民得经十三之进着等部度家电力里如水化高自二理起小物现实加量都两体制机当使点从业本去把性好应开它合还因由其些然前外天政四日那社义事平形相全表间样与关各重新线内数正心反你明看原又么利比或但质气第向道命此变条只没结解问意建月公无系军很情者最立代想已通并提直题党程展五果料象员革位入常文总次品式活设及管特件长求老头基资边流路级少图山统接知较将组见计别她手角期根论运农指几九区强放决西被干做必战先回则任取据处队南给色光门即保治北造百规热领七海口东导器压志世金增争济阶油思术极交受联什认六共权收证改清己美再采转更单风切打白教速花带安场身车例真务具万每目至达走积示议声报斗完类八离华名确才科张信马节话米整空元况今集温传土许步群广石记需段研界拉林律叫且究观越织装影算低持音众书布复容儿须际商非验连断深难近矿千周委素技备半办青省列习响约支般史感劳便团往酸历市克何除消构府称太准精值号率族维划选标写存候毛亲快效斯院查江型眼王按格养易置派层片始却专状育厂京识适属圆包火住调满县局照参红细引听该铁价严龙飞"
    _long = "".join(_r.choice(_pool) for _ in range(3000))
    _edited = _long[:1500] + "×" + _long[1500:]          # 中间插一个字

    def _all_grams(t):
        nm = fp.normalize(t)
        return {fp.sha16(nm[i:i + 4]) for i in range(len(nm) - 3)}

    truth = fp.jaccard(_all_grams(_long), _all_grams(_edited))     # 不截断的地面真值
    est = fp.jaccard(set(fp.ngram_hashes(_long)), set(fp.ngram_hashes(_edited)))
    n_full = len(_all_grams(_long))
    print(f"\nn-gram 截断稳定性（{n_full} grams，远超 cap={fp.NGRAM_CAP}）:")
    print(f"  地面真值 J={truth:.3f}   截断后估计 J={est:.3f}   偏差 {abs(truth - est):.3f}")
    if n_full <= fp.NGRAM_CAP:
        print("  ✗ 测试文本没超过 cap，没测到截断路径")
        ok = False
    elif abs(truth - est) > 0.15:
        print("  ✗ 截断后的估计偏离真值太多 —— 采样不是内容稳定的，"
              "长文的近似重复会从硬闸溜过去")
        ok = False
    else:
        print("  ok（bottom-k 采样，偏差在容忍范围内）")

    # ── 2c. 正例多样性上限必须真的执行 (codex P2 回归) ──
    # 全部候选共用同一个开头形态时, 补满那一趟若不限次数, 单一形态会占满
    # 全部 slot —— 趋同回路等于没断。
    same_shape = [{"title": f"t{i}", "body": "都用同一个开头这句话开场。\n然后各写各的" + str(i)}
                  for i in range(10)]
    picked = fp.cap_by_shape(same_shape, limit=5)
    print(f"\n正例多样性上限: 10 条同开头候选 → 选出 {len(picked)} 条 (上限 5//2=2)")
    if len(picked) > 2:
        print("  ✗ 单一开头形态占了超过一半的 slot，多样性约束没生效")
        ok = False
    else:
        print("  ok（宁可少给，不让单一形态占满）")

    # ── 3. 发牌指纹 ──
    from .fingerprint import angle_key
    d = {"emotional_lever": "焦虑撬动", "human_truth_archetype": "健康焦虑",
         "content_format": "情感叙事", "title_structure": "疑问句"}
    if angle_key(d) != angle_key({**d, "word_tilt": "自嘲", "emotional_intensity": "high"}):
        print("  ✗ angle_key 不该受叠加项影响(否则换个词感就被当成没用过, 台账白记)")
        ok = False
    else:
        print("\n发牌指纹: OK（叠加项不影响 angle_key）")

    print(f"组合空间: {vocab.combination_space()} 组 "
          f"(lever {len(vocab.EMOTIONAL_LEVERS)} × archetype {len(vocab.HUMAN_TRUTH_ARCHETYPES)}"
          f" × format {len(vocab.CONTENT_FORMATS)} × structure {len(vocab.TITLE_STRUCTURES)})")
    print("\nselftest:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


# ══════════════════════════════════════════════════════════════════════
# doctor —— 上线前的那一次"别信文档, 去查库"
# ══════════════════════════════════════════════════════════════════════

_STATE_MARK = {
    "applied": "✓",
    "missing": "✗",
    "old_signature": "△",     # 函数在, 但停在旧签名(库只跑到 004)
    "unprobeable": "?",
    "error": "!",             # 探测本身失败 —— 不等于"没跑迁移"
    "denied": "⛔",           # 表建出来了, 但没发 GRANT(42501) —— 跑 007
}


# W-22: 超线项目的原因标签(core.pipeline_leak 给的)。/health 只给总数, 哪个项目是哪种只在这里看得到。
_LEAK_CAUSE = {
    "delivered_without_commit": "← 同期有飞书同步回来的补录副本(发出去的帖没对回写作台)",
    "not_delivered": "← 飞书里也没同步回来",
    "unknown": "← 原因查不到(补录副本数读失败)",
}


def _print_leak(core, sb) -> None:
    """近 7 天「发了角度没入库」。09-11 起这个数字在库里躺了一周没人看。"""
    try:
        leak = core.pipeline_leak(sb)
    except Exception as exc:  # noqa: BLE001 — doctor 的其它段不该被它拖死
        print(f"\n流程漏斗: 探不到({type(exc).__name__}: {exc})")
        return
    print(f"\n流程漏斗(近 {leak['window_days']} 天): 发角度 {leak['drawn']} / "
          f"入库销账 {leak['consumed']} / 没入库 {leak['leak_pct']}%")
    for prj in leak["projects"]:
        label = prj.get("name") or prj["project_id"][:8]
        cause = _LEAK_CAUSE.get(prj.get("likely_cause"), "")
        synced = prj.get("synced_back")
        tail = f"  {cause}" if cause else ""
        if cause and synced is not None:
            tail += f"(窗口内飞书同步回来 {synced} 条)"
        print(f"  {label:22s} 发 {prj['drawn']:4d}  入库 {prj['consumed']:4d}  "
              f"没入库 {prj['leak_pct']:3d}%{tail}")
    if not leak["ok"]:
        print(f"\n  ⚠️ {leak['note']}")
        print("     只作参考: 牌在存档、或发出去以后被 tv-sync 从查重底稿对回来时才销(W-38), 没写的、写了没发的本来就不销。"
              "发出去的帖 tv-sync 每晚会自己对回来或补录 —— 别手动 `ingest --xlsx` 补(补成副本就再也认不回写作台的稿)。")


def _ingest(core, sb, args) -> int:
    from pathlib import Path as _P
    from . import ingest as I
    parsed = I.read_published_xlsx(args.xlsx, sheet=args.sheet,
                                   title_col=args.title_col, body_col=args.body_col)
    print(f"表 {args.xlsx}: 形状={parsed['shape']}, 解析到 {len(parsed['rows'])} 条, "
          f"带 version_id(真走过 commit)跳过 {parsed['skipped_with_lineage']} 条, "
          f"空行 {parsed['skipped_empty']} 条")
    for r in parsed["rows"][:5]:
        print(f"  第 {r.row} 行  {r.title[:24]!r}  正文 {len(r.body)} 字")
    if len(parsed["rows"]) > 5:
        print(f"  … 还有 {len(parsed['rows']) - 5} 条")
    source = args.source or _P(args.xlsx).name
    out = core.ingest_published(
        sb, args.project, [{"title": r.title, "body": r.body} for r in parsed["rows"]],
        user_id=args.user, team_id=args.team or args.user, source=source, dry_run=args.dry_run)
    skipped = (f"指纹库里已有 {out['skipped_already_fingerprinted']} 条、"
               f"表内重复 {out['skipped_duplicate_in_sheet']} 条(都跳过)")
    if args.dry_run:
        print(f"\n--dry-run: 会写 {out['to_write']} 条; {skipped}。没动库。")
        return 0
    print(f"\n{skipped}; 建身份 {out['minted']}/{out['to_write']}, 写指纹 "
          f"{out['fingerprinted']}, batch_id={out['batch_id']}, 带标题向量={out['embedded']}")
    rc = 0
    if out["identity_error"]:
        print(f"  ⚠️ 身份没建全: {out['identity_error']}。没建成的行**重跑本命令**会"
              "补上(已有指纹的行会被跳过, 不会翻倍)。")
        rc = 1
    if out.get("fingerprint_error") or out["fingerprinted"] < out["minted"]:
        why = f"({out['fingerprint_error']})" if out.get("fingerprint_error") else ""
        print(f"  ⚠️ 有 {out['minted'] - out['fingerprinted']} 条建了身份没写上指纹{why} —— "
              "**不要重跑本命令**(重跑看不到它们的指纹, 会再建一份身份); 跑 "
              f"`python -m deskcore.cli backfill --project {args.project}`, 它按 "
              "version_id 幂等, 会把有身份没指纹的行补上。")
        rc = 1
    return rc


def _fmt_shares(d: dict | None, *, top: int = 12, floor: float = 0.0) -> str:
    items = sorted(((k, v) for k, v in (d or {}).items() if v is not None and v >= floor), key=lambda kv: -kv[1])
    return " · ".join(f"{k} {v:.3f}" for k, v in items[:top]) or "-"


def _print_profile(prof: dict) -> None:
    """angle-prior --project 的人读版: 阶段、先验从哪来、四张 π 表、提升和带子。"""
    tv, lift, mix = prof.get("tv") or {}, prof.get("lift") or {}, prof.get("mix") or {}
    print(f"项目 {prof.get('project_id')} · 阶段 {prof.get('stage')} (已出标签 {prof.get('n_res')}) · "
          f"全局先验 {prof.get('ps')}" + (f" ({prof.get('prior_age_min')} 分钟前)" if prof.get("prior_age_min") is not None
                                    else "") + f" · 项目块 {prof.get('pp')}")
    print(f"TV: 当前 {tv.get('current') or '-'} · 对照 {', '.join(tv.get('ids') or []) or '-'} · 同品牌 "
          f"{', '.join(tv.get('brand_ids') or []) or '-'}(上一期 {', '.join(tv.get('earlier_ids') or []) or '-'}) · "
          f"品类 {tv.get('category') or '-'}")
    ref = prof.get("ref") or {}
    print(f"配比参照: {ref.get('source')} {ref.get('ids') or ''} · 近{mix.get('window_days')}天 {mix.get('posts')} 篇 "
          f"({mix.get('per_day')}/天) · 已发问句占比(收缩后) q={mix.get('question_share', 0):.3f}")
    pi = prof.get("pi") or {}
    print(f"\n内容形式 π: {_fmt_shares(pi.get('content_format'))}")
    print(f"标题句式 π: {_fmt_shares(pi.get('title_structure'))}")
    print(f"    P(疑问句)={lift.get('p_question', 0):.3f}  P*={lift.get('p_star', 0):.3f}  带子 "
          f"[{(lift.get('band') or [0, 0])[0]:.3f}, {(lift.get('band') or [0, 0])[1]:.3f}]  "
          f"L_T {_fmt_shares(lift.get('title'))}  品牌层 {_fmt_shares(lift.get('title_brand'))}  "
          f"本项目标题起量 {lift.get('title_successes')}")
    print(f"情绪杠杆 π: {_fmt_shares(pi.get('emotional_lever'))}")
    print(f"    提升 L (β={lift.get('beta')}): {_fmt_shares(lift.get('emotional_lever'))}")
    print(f"人性原型 π: {_fmt_shares(pi.get('human_truth_archetype'), floor=0.02)}")
    ex = prof.get("extras") or {}
    print(f"情绪浓度: {_fmt_shares(ex.get('emotional_intensity'))} · 时效: {_fmt_shares(ex.get('trend_dependencies'), top=4)}")
    ext = prof.get("ext") or {}
    print(f"\n外部参考: 品类 {ext.get('category') or '-'} · {ext.get('state')} · 可用 {ext.get('eligible', 0)} 篇 · "
          f"ok={ext.get('ok')} · 近14天 {ext.get('recent_14d')} · {', '.join(ext.get('top_structures') or [])}")
    hits = prof.get("hits") or []
    print(f"起量帖: 本项目 {sum(1 for h in hits if h.get('own'))} 篇 · 同品牌其他期 {sum(1 for h in hits if not h.get('own'))} 篇")
    w = prof.get("working") or {}
    if w:
        print(f"已出标签 {w.get('resolved')} 篇, 起量 {w.get('successes')} 篇 · 按标题 {w.get('by_title')}")


def _angle_prior(args) -> int:
    """发牌 v2 的先验(只读)。--project 打印 Profile; --backtest 跑 §5.6 的两道闸(--cells 给了就离线, 不连库)。"""
    import json as _json
    from . import priors, priors_backtest as bt
    rc = 0
    if args.backtest:
        if args.cells:
            sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent / "scripts"))
            import build_angle_priors as bap
            with open(args.cells, encoding="utf-8") as fh:
                cells = bap.parse_cells(_json.load(fh))
            spans = None
            if args.mix:
                with open(args.mix, encoding="utf-8") as fh:
                    spans = {str(r["p"]): tuple(str(r.get("span") or "/").split("/")) for r in _json.load(fh)}
        else:
            from . import core, store
            sb = core.sb()
            notes, answers = store.tv_notes_outcomes(sb), store.tv_title_answers(sb)
            if notes is None or answers is None:
                print("truth_vault 读不到(见上面的 WARN), 回测没跑。")
                return 1
            cells, spans = bt.cells_from_notes(notes, answers)
        res = bt.backtest(cells, spans)
        print(_json.dumps(res, ensure_ascii=False, indent=2) if args.json else bt.format_report(res))
        if not (res["gates"]["gate1_reference"]["pass"] and res["gates"]["gate2_shipped"]["pass"]):
            rc = 1
    if args.project:
        from . import core, store
        sb = core.sb()
        row = store.project_row(sb, args.project) or args.project
        prof = priors.get_profile(sb, row, budget_s=args.wait)
        if args.json:
            _print(prof)
        else:
            _print_profile(prof)
    return rc


def _angle_sim_profile(args, *, live: bool):
    """angle-sim 用哪个 Profile: --profile 给的 JSON(angle-prior --json 的输出) > vendored 快照里的 TV 项目号(只有聚合数,
    起量帖按配比合成) > 写作台项目 uuid 现读(只读, live=True 时才走)。"""
    from . import drawsim as ds, priors
    if args.profile:
        with open(args.profile, encoding="utf-8") as fh:
            return json.load(fh)
    prof = ds.fixture_profile(args.project) if args.project else None
    if prof is not None or not live:
        return prof
    from . import core, store
    sb = core.sb()
    row = store.project_row(sb, args.project) or args.project
    return priors.get_profile(sb, row, budget_s=args.wait)


def _angle_sim(args, *, live: bool = False) -> int:
    """发牌 v2 的模拟(§5.6): 假台账、按天发牌, 5 张/天判上线闸(几个 seed 平均), 10 张/天只报数。不写库。"""
    from . import drawsim as ds
    prof = _angle_sim_profile(args, live=live)
    if prof is None:
        print(f"angle-sim: 没有 {args.project} 的 Profile(不是快照里的 TV 项目号, 也没给 --profile)")
        return 2
    rep = ds.run(prof, days=args.days, per_day=args.per_day, seeds=range(max(args.seeds, 1)))
    if args.json:
        _print(rep)
    else:
        print(ds.format_report(rep))
    return 0 if (not rep["gated"] or rep["pass"]) else 1


def _tv_map(core, sb, args) -> int:
    from . import store as S
    if args.action == "add":
        if not (args.tv_project and args.project):
            print("add 需要 --tv-project 与 --project")
            return 2
        S.tv_map_upsert(sb, args.tv_project, args.project,
                        ingest_target=args.ingest_target, note=args.note)
    rows = S.tv_project_map(sb)
    if not rows:
        print("tv_project_map 是空的 —— 用 `tv-map add --tv-project SPX_phase1 "
              "--project <uuid> --ingest-target` 加。")
    for r in rows:
        mark = "← 补录目标" if r.get("ingest_target") else ""
        print(f"  {r['tv_project_id']:16s} → {r['project_id']}  {mark} {r.get('note') or ''}")
    _print_missing_judge(core, sb)
    _print_comment_judge_scope(core, sb)
    return 0


def _print_missing_judge(core, sb) -> None:
    """对照表后面跟一段: 还在写、却没接上的项目。查不出来只说一句, 不影响上面那张表。"""
    try:
        missing = core.projects_missing_judge(sb)
    except Exception as e:                              # noqa: BLE001 — 清点失败不该让 tv-map 整条命令报错
        print(f"\n(没查出「在写但没接」的项目: {type(e).__name__}: {e})")
        return
    if not missing:
        print(f"\n近 {core.MISSING_JUDGE_DAYS} 天存过稿子的项目都接上了。")
        return
    print(f"\n近 {core.MISSING_JUDGE_DAYS} 天存过稿子、但没接判定服务的项目({len(missing)} 个) —— "
          "打分、合规检查、规则检查、评论整组判定在它们上面都不跑:")
    for m in missing:
        print(f"  {m['name']}({m['brand'] or '没填品牌'})  {m['batches']} 批  {m['project_id']}")
    print("  接上: python -m deskcore.cli tv-map add --tv-project <TV项目号> --project <上面的 id>")


def _print_comment_judge_scope(core, sb) -> None:
    """只读清点 score_comments 评论判定的实际状态分布与项目应接入范围(无记录时不额外打字, 不影响既有输出)。"""
    fn = getattr(core, "comment_judge_scope_report", None)
    if not callable(fn):
        return
    try:
        rep = fn(sb)
    except Exception as e:                              # noqa: BLE001 — 清点失败不该影响 tv-map 主输出
        print(f"\n(没查出评论工具接入范围: {type(e).__name__}: {e})")
        return
    if not rep or not rep.get("total_calls"):
        return
    by_st = ", ".join(f"{k}={v}" for k, v in sorted((rep.get("by_status") or {}).items()))
    print(f"\n近 {rep['window_days']} 天 score_comments 调用清点(共 {rep['total_calls']} 次: {by_st}; "
          f"远端完成判定 {rep['remote_judged_calls']} 次/整组通过 {rep['remote_passed_calls']} 次, "
          f"纯本地检查(未配置, 不计通过) {rep['local_only_calls']} 次):")
    for p in rep.get("expected_remote_degraded") or ():
        print(f"  [预期接入却失效] {p['name']}({p['brand'] or '没填品牌'})  {p['calls']} 次  "
              f"状态={p['statuses']}  {p['project_id']}")
    for p in rep.get("unmapped_active") or ():
        print(f"  [待核实应接入范围·当前纯本地检查] {p['name']}({p['brand'] or '没填品牌'})  "
              f"{p['calls']} 次  {p['project_id']}")
    for p in rep.get("expected_local_only") or ():
        print(f"  [预期纯本地检查] {p['name']}({p['brand'] or '没填品牌'})  {p['calls']} 次  {p['project_id']}")


def _tv_resolve(core, sb, args) -> int:
    try:
        out = core.tv_resolve(sb, args.note, ingest=args.ingest)
    except ValueError as e:
        print(f"没判: {e}")
        return 2
    print(out["note"])
    return 0 if out["resolved"] else 1


# AU-F02b(2026-12, TV D-173 第 7 条): 改指之前配上的对照重对一次(core._repoint_selection)。默认 dry: 只读 audit_log、
# 只报会挪哪几条, 一行都不因它多写 —— 合并后的第一个 cron 夜就只报数, 不用先改环境变量。看过清单、要挪的那一晚在 cron 服务上设
# TV_SYNC_RECHECK_REPOINTED=apply(同 TV_SYNC_RELINK_MAX 的先例, 不改启动命令), 挪完删掉这个变量回到 dry; off = 一行 audit_log
# 都不读。命令行 --recheck-repointed 比环境变量优先。
TV_REPOINT_ENV = "TV_SYNC_RECHECK_REPOINTED"
TV_REPOINT_CHOICES = ("off", "dry", "apply")
TV_REPOINT_DEFAULT = "dry"


def _tv_repoint_mode(args) -> str | None:
    """这一次 tv-sync 的改指重对: None(off) / "dry" / "apply"。认不出的环境变量值按默认(dry, 不写)并提示一句。"""
    import os
    raw = getattr(args, "recheck_repointed", None)
    if raw is None:
        raw = (os.environ.get(TV_REPOINT_ENV) or "").strip().lower() or TV_REPOINT_DEFAULT
        if raw not in TV_REPOINT_CHOICES:
            print(f"⚠️ {TV_REPOINT_ENV}={raw!r} 认不出(只认 {' / '.join(TV_REPOINT_CHOICES)}), 按 {TV_REPOINT_DEFAULT}")
            raw = TV_REPOINT_DEFAULT
    return None if raw == "off" else raw


def _exc_label(exc: BaseException) -> str:
    """异常的类型名 + 错误码(有才带), **不带异常消息**(同 feishuexport._exc_label / app._exc_label, X1a):
    PostgREST 的 ``Failing row contains (…)`` 是整行数据, httpx 的消息里有请求 URL —— 每晚的 cron 日志进 Railway, 原文不进。"""
    label = type(exc).__name__
    code = getattr(exc, "code", None)
    if isinstance(code, (str, int)) and not isinstance(code, bool) and str(code).strip():
        label += f" code={str(code)[:16]}"
    return label


# 每晚那一趟跑没跑、成没成, 记一行 batch_metrics(2026-12-22)。原来只有 cron 的日志、Railway 只留 7 天, 哪晚没跑、哪个项目
# 炸了, 过一周就查不到。不加表: meta.mode 分得开, batch_id / project_id 空着, 读这张表的地方本来就都按 mode 或 batch_id 筛。
# 开跑先记 running, 跑完改成结局 —— 中途被杀的那晚留着 running, 一行都没有就是没跑。只记 --all 的真同步(cron 那一条;
# 人手动跑同一条命令也记, railway = false)。记不上只打一行, 不影响同步。查法见 docs/deskcore-runbook.md §1.5。
NIGHTLY_MODE = "tv_sync_run"
# user_id 那一列非空、没有外键; 这一趟不是哪个写手跑的, 用全零的 uuid 占位
NIGHTLY_USER = "00000000-0000-0000-0000-000000000000"


def _tv_sync_logged(core, sb, args) -> int:
    """``_tv_sync`` 外面包一层留痕。结局: ok(退出码 0)/ partial(有项目炸了、或有一步没做成)/ failed(一个项目都没对成, 或没跑完就抛了)。"""
    if not args.all or args.tv_project or args.dry_run or getattr(args, "rescore_misses", False):
        return _tv_sync(core, sb, args)
    import os
    import time
    from . import store as S
    t0 = time.monotonic()
    meta = {"v": 1, "mode": NIGHTLY_MODE, "status": "running", "write_tv": bool(args.write_tv),
            "railway": bool(os.environ.get("RAILWAY_SERVICE_ID"))}
    row_id = None

    def save() -> None:
        nonlocal row_id
        try:
            if row_id is None:                          # 开跑那一下没记上的, 收尾时补一行
                row_id = S.insert_commit_metrics(sb, project_id=None, user_id=NIGHTLY_USER, phase_ms={}, counters={},
                                                 meta=dict(meta))
            else:
                S.update_commit_metrics_meta(sb, row_id, dict(meta))
        except Exception as exc:                        # noqa: BLE001 — 留痕写不进去不是同步的事
            print(f"\n⚠️ 这一晚的结局没记进库: {_exc_label(exc)}")

    save()
    try:
        rc = _tv_sync(core, sb, args, meta)
        synced = meta.get("projects", 0) - len(meta.get("crashed") or {})
        meta["status"] = "ok" if not rc else "partial" if synced else "failed"
        return rc
    except BaseException as exc:
        meta.update(status="failed", error=_exc_label(exc))
        raise
    finally:
        meta["elapsed_s"] = int(time.monotonic() - t0)
        save()


def _tv_sync(core, sb, args, record: dict | None = None) -> int:
    """``record``: 这一趟的留痕(``_tv_sync_logged``), 往里填同步了几个 TV 项目、哪几个炸了或没全成。"""
    from . import store as S
    if not args.tv_project and not args.all:
        print("要 --tv-project <id> 或 --all")
        return 2
    targets = ([args.tv_project] if args.tv_project else
               sorted({m["tv_project_id"] for m in S.tv_project_map(sb)}))
    if not targets:
        print("tv_project_map 是空的, 没有可同步的 TV 项目。")
        return 1
    if getattr(args, "rescore_misses", False):
        return _tv_rescore_misses(core, sb, args, targets)
    repoint = _tv_repoint_mode(args)
    crashed: dict[str, str] = {}                        # {TV 项目: 异常类型}
    rcs: dict[str, int] = {}                            # {TV 项目: 退出码}
    if record is not None:
        record.update(projects=len(targets), crashed=crashed, warned=[])
    for tv in targets:
        rc = 0
        try:
            out = core.tv_sync(sb, tv, dry_run=args.dry_run, write_tv=args.write_tv,
                               since=args.since, rematch=args.rematch, gate_all=getattr(args, "gate_all", False),
                               recheck_repointed=repoint)
        except Exception as exc:                        # noqa: BLE001
            # 一个 TV 项目炸了(锁 / 库 / 映射), 别让 --all 把后面的项目一起跳掉: 这是
            # 每天只跑一次的 cron, 一个项目的错不该让其它项目当天一行对照都没有
            # (TV 2026-10-08 审计 A-02)。记下来、退出码非零, 继续下一个。
            print(f"\n{tv}: ❌ tv-sync 失败: {_exc_label(exc)}")
            crashed[tv], rcs[tv] = _exc_label(exc), 1
            continue
        head = "[dry-run] " if args.dry_run else ""
        print(f"\n{head}{tv}: {out['note']}")
        print(f"  写作台版本 {out['versions']} 条(项目 {len(out['desk_projects'])} 个"
              # 2026-11-26: item 存过的另一版, 对照用的那一版对不上时才拿来对(core._match_with_older); 对上几篇在上面那行的「其中」里
              + (f"; 另有存过的另一版 {out['older_versions_indexed']} 条, 对不上时才对"
                 if out.get("older_versions_indexed") else "")
              + f"), 对照写入 {out['links_written']}, 回填 TV {out['tv_backfilled']}")
        ing = out.get("ingest")
        if ing:
            print(f"  补录: 收到 {ing['received']}, 要写 {ing['to_write']}, 指纹库已有 "
                  f"{ing['skipped_already_fingerprinted']}, 表内重复 "
                  f"{ing['skipped_duplicate_in_sheet']}, 建身份 {ing['minted']}, "
                  f"写指纹 {ing['fingerprinted']}")
            fp_failed = bool(ing.get("fingerprint_error")) or ing["fingerprinted"] < ing["minted"]
            id_failed = bool(ing.get("identity_error"))
            missing = ing["minted"] - ing["fingerprinted"]
            if fp_failed and id_failed:
                left = ing.get("skipped_after_failure", 0)
                print(f"  ⚠️ 两种半途失败同时发生: {missing} 条建了身份没写上指纹"
                      f"({ing.get('fingerprint_error') or ''}), 另有几行身份没建成"
                      f"({ing['identity_error']})"
                      + (f", 还有 {left} 条因此没处理到" if left else "")
                      + f"。顺序必须是: **先**跑 `backfill --project "
                      f"{out['ingest_target']}` 把指纹补上, **然后**再跑一次 tv-sync 补没建成"
                      "的和没处理到的。别反过来, 也别现在就重跑 tv-sync。")
                rc = 1
            elif fp_failed:
                left = ing.get("skipped_after_failure", 0)
                print(f"  ⚠️ 有 {missing} 条建了身份没写上指纹"
                      f"({ing.get('fingerprint_error') or ''}) —— **先**跑 `backfill --project "
                      f"{out['ingest_target']}` 补指纹, **不要**重跑 tv-sync 指望它补这几条"
                      + (f"; 另有 {left} 条因此没处理到(记为 unmatched), backfill 之后"
                         "**再**跑一次 tv-sync 补它们" if left else ""))
                rc = 1
            elif id_failed:
                print(f"  ⚠️ 身份没建全: {ing['identity_error']} —— 重跑 tv-sync 即可, "
                      "已有的会被跳过")
                rc = 1
            if ing.get("chunk_error"):
                # 补录某一块炸了(锁 / 库): 已对上的对照照常写了, 没处理的记 unmatched 明晚重来 —— 但这不是
                # 一次健康的同步, 退出码得非零, 否则 Railway 的 cron 日志里它和正常跑长得一样 (codex review on #93)。
                print(f"  ⚠️ 补录有一块炸了({ing['chunk_error']}), {ing.get('skipped_after_failure', 0)} 条记为 "
                      "unmatched、明晚重来; 已对上的对照照常写了。")
                rc = 1
        sn = out.get("snapshots") or {}
        if not sn.get("applied", True):
            print("  · 查重底稿: 018 没跑, 没有底稿可对(对不上的照旧补录)")
        elif (sn.get("matched_notes") or sn.get("failed_notes") or sn.get("repaired") or sn.get("waiting_post")
              or sn.get("undated") or sn.get("held_rival")):
            # W-38: 写作台查过重、没存过档的稿子, 发出去以后按内容对回来、转成版本
            print(f"  查重底稿(W-38): {sn['matched_notes']} 篇帖对上了没存档的底稿, 转成版本 {sn['promoted']}"
                  f"(新建 {sn['minted']}), 销牌 {sn['angles_consumed']}, 写指纹 {sn['fingerprinted']}"
                  + (f"(其中 {sn['same_night']} 篇是改写过的, 按主索引的规矩连上今晚转正的版本)" if sn.get("same_night") else "")
                  + (f"; 其中 {sn['writer_edit']} 篇对上的是 record_edit 记下的写手手改版(不销牌、不算改稿差异)"
                     if sn.get("writer_edit") else "")
                  + (f"; {sn['held_rival']} 篇和今晚转正的、存过档的分不出, 没补录, 明晚再对" if sn.get("held_rival") else "")
                  + (f"; {sn['undated']} 篇对得上底稿、还没填发布日期, 没补录, 填了再对" if sn.get("undated") else "")
                  + (f"; 补齐前一晚转了一半的 {sn['repaired']}" if sn.get("repaired") else "")
                  + (f"; 转了一半、帖不在这个 TV 项目里的 {sn['waiting_post']} 份补了指纹和销牌, 等连着帖的那个 TV 项目"
                     "记转正" if sn.get("waiting_post") else "")
                  + (f"; {sn['failed_notes']} 篇这晚没转成、没补录, 明晚再试" if sn.get("failed_notes") else "")
                  + (f"(其中 {sn['superseded']} 份底稿刚存了档, 明晚按存的那一版对)" if sn.get("superseded") else ""))
        if sn.get("held"):
            print(f"  ⚠️ 读不出查重底稿, 这晚 {sn['held']} 篇对不上的没补录(记 unmatched, 明晚再对)。")
        if sn.get("error"):
            print(f"  ⚠️ 查重底稿那一步出错: {sn['error']} —— 已对上的对照照常写了; 没做完的明晚接着做。")
            rc = 1
        pf = out.get("published_fp") or {}
        if pf.get("to_write"):
            # W-40: 对上写作台版本的帖, 发出去的文字记在那一版下(按文字幂等; 第一晚会把以前对上的一起补上)
            print(f"  帖的文字进指纹库(W-40): " + (f"会记 {pf['to_write']} 篇" if out.get("dry_run") else
                                                 f"记了 {pf['written']} 篇")
                  + f"(核了 {pf['checked']} 篇对上写作台版本的帖, 其余的文字已经在库里)")
        if pf.get("error"):
            print(f"  ⚠️ 帖的文字没记进指纹库: {pf['error']} —— 对照照常写了; 下一晚按文字再补。")
            rc = 1
        gp = out.get("fingerprint_gap") or {}
        if gp.get("missing"):
            # 外部评审 11-04 F05: 写作台定稿版本一行指纹都没有(比如改稿时进程被杀), 查重看不见那篇旧稿
            print(f"  ⚠️ 写作台定稿版本没有指纹行的 {gp['missing']} 个: "
                  + ("预演, 没补" if out.get("dry_run") else f"已按 backfill 补回 {gp['rebuilt']} 行")
                  + "; " + ", ".join(f"{s['version_id'][:8]}" for s in gp.get("samples") or []))
        if gp.get("unrepaired"):
            # codex review on #146: 补过之后还是没有行的, 不能只在 missing 里一闪而过
            print(f"  ⚠️ 写作台定稿版本补过之后还是没有指纹行的 {gp['unrepaired']} 个: "
                  + ", ".join(f"{s['version_id'][:8]}" for s in gp.get("unrepaired_samples") or [])
                  + " —— 查重看不见它们; 手动 `python -m deskcore.cli backfill --project <项目>` 后再看。")
            rc = 1
        if gp.get("unverified"):
            # review on #146: 锁没等到(IngestBusy)或半途出错时, 看着缺的那几版也要点名, 不能只剩一句 error
            print(f"  ⚠️ 写作台定稿版本看着没有指纹行、这晚没核成的 {gp['unverified']} 个: "
                  + ", ".join(f"{s['version_id'][:8]}" for s in gp.get("unverified_samples") or [])
                  + " —— 查重可能看不见它们; 明晚再核。")
            rc = 1
        if gp.get("error"):
            print(f"  ⚠️ 补定稿版本的指纹失败: {gp['error']} —— 对照照常写了; 明晚再补, 急的话手动 "
                  "`python -m deskcore.cli backfill --project <项目>`。")
            rc = 1
        ed = out.get("edit_diffs") or {}
        if ed:
            print(f"  改动差异: 算了 {ed.get('computed', 0)} 对(改过的 {ed.get('changed', 0)}, 补算以前的 "
                  f"{ed.get('backfilled', 0)}, 重算 {ed.get('recomputed', 0)}), 写入 {ed.get('written', 0)}"
                  + (f"; 对照补上 lag {ed['lag_filled']} 条" if ed.get("lag_filled") else "")
                  + (f"; 降回旧口径 {ed['demoted']} 行" if ed.get("demoted") else "")
                  + (f"(其中飞书里删了的 {ed['vanished']} 篇)" if ed.get("demoted") and ed.get("vanished") else ""))
        if ed.get("error"):
            # 对照已经照常写了; 但差异一行没进库, 每周摘要就一直出不来 —— 不能让 cron 日志看起来健康(codex review on aw#107)
            print(f"  ⚠️ 改动差异没写成: {ed['error']} —— 先跑 `python -m deskcore.cli doctor` 看 013 上没上; "
                  "对照不受影响, 修好后下一晚会把没算的补上。")
            rc = 1
        if ed.get("demote_error"):
            print(f"  ⚠️ 该降回旧口径的差异行没降成: {ed['demote_error']} —— 这几行还会进每周摘要; 下一晚会再降。")
            rc = 1
        if ed.get("lag_error"):
            print(f"  ⚠️ 对照的 lag_days 没写回: {ed['lag_error']} —— 本次差异已按补出的 lag 排除抄回的那版, 下一晚会再补。")
            rc = 1
        if ed.get("vanished_error"):
            print(f"  ⚠️ 查不了飞书里删了哪些篇(v_notes_vanished): {ed['vanished_error']} —— 删了的篇的差异这晚没降, "
                  "还会进每周摘要; 下一晚会再查。")
            rc = 1
        rc = max(rc, _print_tv_drift(out, tv))
        rc = max(rc, _print_tv_repoint(out))
        rc = max(rc, _print_tv_gate(out))
        for smp in out["ambiguous_samples"]:
            print(f"  ? 分不出 {smp['note_id']} 「{smp['title']}」: "
                  + "; ".join(f"{c['version_id'][:8]}({c['score']}, {c['lag_days']}d)"
                              for c in smp["candidates"]))
        rcs[tv] = rc
    if record is not None:
        record["warned"] = [tv for tv, bad in rcs.items() if bad and tv not in crashed]
    rc = max(rcs.values())
    if args.all and not args.dry_run:
        # W-38: 查重底稿留够天数就删(存的是稿子全文)。一晚一次, 不按 TV 项目
        try:
            pruned = core.prune_snapshots(sb)
        except Exception as exc:                        # noqa: BLE001
            print(f"\n⚠️ 删过期的查重底稿失败: {type(exc).__name__}: {exc} —— 明晚再删。")
            rc = 1
        else:
            if pruned:
                print(f"\n查重底稿: 删了 {pruned} 行超过 {core.SNAPSHOT_RETAIN_DAYS} 天的")
        rc = max(rc, _tv_sync_reembed(core, sb))
    return rc


def _print_tv_repoint(out: dict) -> int:
    """改指重对(AU-F02b)的一行。没开、或这个 TV 项目一条都没选上就不提。读不到 audit_log / 对照的 updated_at: 记一行 ⚠️,
    这晚没重对、别的照常; 只有 apply 退出码 1(要挪的那晚没挪成, 要人知道) —— dry 是每晚的默认, 读挂了也回 0, 不然一个一直读不到
    的原因(权限收回、语句超时、表改了)会让每晚的 cron 都红, 直到有人设 off。
    dry 时会挪的每一条都在上面「正文核对」的 ↻ 样本里(预演全列)。"""
    dr = out.get("drift") or {}
    mode = dr.get("repoint_mode")
    if not mode:
        return 0
    if dr.get("repoint_read_error"):
        print(f"  ⚠️ 改指重对(AU-F02b, {mode})没做: {dr['repoint_read_error']} —— 这晚别的照常; 明晚再读"
              + ("。" if mode == "apply" else
                 f"(预演读不到不算这晚失败; 一直读不到就在 cron 服务上设 {TV_REPOINT_ENV}=off)。"))
        return 1 if mode == "apply" else 0
    if not dr.get("repoint_selected"):
        return 0
    head = "预演, 一条都不挪" if mode == "dry" else "真挪"
    print(f"  改指重对(AU-F02b, {head}): 改指之前配上的对照 {dr['repoint_selected']} 条, "
          + (f"会挪 {dr.get('repoint_would_move', 0)}" if mode == "dry" else f"挪了 {dr.get('repoint_moved', 0)}")
          + f", 不挪 {dr.get('repoint_kept', 0)}")
    if mode == "dry" and dr.get("repoint_would_move", 0) > (dr.get("relink_max") or 0):
        print(f"  ⚠️ apply 那晚会挪的 {dr['repoint_would_move']} 条超过每晚上限 {dr.get('relink_max')}(连同 W-34 要挪的): "
              "一条都不会挪。看过清单都该挪, apply 那晚同时设 TV_SYNC_RELINK_MAX(runbook §1.13)。")
    return 0


def _print_tv_gate(out: dict) -> int:
    """回流闸那一步(tv_sync 的最后一步)的一行。回这一段该给的退出码: 这一步自己出错才非零(同别的附加步骤: 对照照常
    写了, 但不该让 cron 日志看着像一次健康的同步); 020 没跑、dry-run、时间用完没判完都不算错。"""
    g = out.get("gate") or {}
    if g.get("applied") is None:
        return 0                                        # dry-run: 不跑, 不提
    if g.get("applied") is False:
        print("  · 回流闸: 020 没跑, 这一步跳过(每篇已发的帖没有结论, 读的各处照没有闸时的口径)")
        return 0
    if g.get("error") and "scope" not in g:
        print(f"  ⚠️ 回流闸这一步没跑成: {g['error']} —— 对照照常写了; 各行留着上一晚的结论, 明晚再判。")
        return 1
    by_gate: dict[str, int] = {}
    by_origin: dict[str, int] = {}
    for origin, per in (g.get("counts") or {}).items():
        for gate, n in per.items():
            by_gate[gate] = by_gate.get(gate, 0) + n
            by_origin[origin] = by_origin.get(origin, 0) + n
    print(f"  回流闸: 范围 {g.get('scope', 0)} 行, 判了 {g.get('judged', 0)}(改了 {g.get('changed', 0)}, 只刷新时间 "
          f"{g.get('touched', 0)}): "
          + " / ".join(f"{k} {by_gate.get(k, 0)}" for k in ("pass", "fail", "unsure", "hold", "withdrawn"))
          + "; 来源 " + " / ".join(f"{k} {v}" for k, v in sorted(by_origin.items()))
          + (f"; 飞书里刚不见、留着上一晚结论的 {g['kept_in_grace']}" if g.get("kept_in_grace") else "")
          + (f"; 这晚没读到、没动的 {g['unread']}" if g.get("unread") else "")
          + (f"; 重合没量完的 {g['overlap_left']}(明晚接着量)" if g.get("overlap_left") else "")
          + ("; 时间用完, 没写完的明晚先判" if g.get("partial") else "")
          + f"; {g.get('elapsed_s', 0)} 秒")
    rc = 0
    if g.get("vanished_error"):
        print(f"  ⚠️ 回流闸查不了飞书里删了哪些篇(v_notes_vanished): {g['vanished_error']} —— 这晚没读到的帖没判, 明晚再查。")
        rc = 1
    if g.get("error"):
        print(f"  ⚠️ 回流闸的结论没写全: {g['error']} —— 写进去的是对的, 没写的留着上一晚的, 明晚再判。")
        rc = 1
    return rc


def _tv_rescore_misses(core, sb, args, targets: list[str]) -> int:
    """`tv-sync --rescore-misses`: 只给对不上的旧对照补分数(core.tv_rescore_misses), 不同步。"""
    rc = 0
    for tv in targets:
        try:
            out = core.tv_rescore_misses(sb, tv, getattr(args, "rescore_days", None), dry_run=args.dry_run)
        except Exception as exc:                        # noqa: BLE001 — 一个项目炸了不拖住后面的
            print(f"\n{tv}: ❌ 补分数失败: {type(exc).__name__}: {exc}")
            rc = 1
            continue
        head = "[dry-run] " if args.dry_run else ""
        print(f"\n{head}{tv}: 对不上、还没有分数的对照 {out['candidates']} 条(这晚读得到的), 算出分数 {out['scored']}"
              f"(其余没正文 / 太短没得比), " + ("没写" if args.dry_run else f"写入 {out['written']}"))
        if out.get("error"):
            print(f"  ⚠️ 没写全: {out['error']} —— 再跑一次即可(只补还空着的)。")
            rc = 1
    return rc


def _tv_sync_reembed(core, sb) -> int:
    """同步完顺手补标题向量(core.reembed_after_sync, 每晚最多 TV_SYNC_REEMBED_MAX 行)。回这一段该给的退出码。
    放在所有同步之后、单独兜住: 补不成只报警告 + 退出码 1, 这晚写进去的对照一行不动。"""
    try:
        rv = core.reembed_after_sync(sb)
    except Exception as exc:                            # noqa: BLE001
        print(f"\n⚠️ 标题向量没补成: {type(exc).__name__}: {exc} —— 对照照常写了; 明晚再补。")
        return 1
    if rv.get("skipped"):
        print("\n标题向量: 这个部署没配 embedding(GOOGLE_API_KEY), 没补。")
        return 0
    if not rv.get("pending"):
        if rv.get("error"):                             # 先看故障再看「没有要补的」(复审 2026-10-30): pending 是 0 也可能是没补成
            print(f"\n⚠️ 标题向量没补成: {rv['error']} —— 对照照常写了; 明晚再补。")
            return 1
        return 0
    print(f"\n标题向量(每晚最多补 {core.TV_SYNC_REEMBED_MAX} 行): 补了 {rv['fixed']}/{rv['pending']} 行"
          f"(项目 {rv['projects']} 个; 缺向量 {rv['missing_vector']}, 换模型作废 {rv['stale_model']})"
          + (f", {rv['failed']} 行没补上" if rv.get("failed") else "")
          + ("; 到了这一步的时间上限, 先停" if rv.get("stopped_early") else "")
          + ("; 可能还有没轮到的, 明晚接着补" if rv.get("capped") else ""))
    if rv.get("error"):
        print(f"  ⚠️ {rv['error']} —— 对照照常写了; 这几行明晚再补, 连着几晚都这样就查 embedding 的 key / 配额。")
        return 1
    return 0


def _print_tv_drift(out: dict, tv: str) -> int:
    """已对上的对照 TV 正文变了没有(W-34)。回这一段该给的退出码。"""
    dr = out.get("drift") or {}
    keys = ("seeded", "text_changed", "replaced", "weak_title", "kept_after_rematch", "relinked", "deferred", "blocked",
            "clear_missed", "unverifiable", "no_body_kept", "over_cap", "fp_held", "ingested_text_changed", "ingested_seeded",
            "repoint_would_move")
    if not any(dr.get(k) for k in keys) and not dr.get("clear_error") and not dr.get("fp_error"):
        return 0
    print(f"  正文核对: 第一次记指纹 {dr.get('seeded', 0)}, 改过字还是那一篇 {dr.get('text_changed', 0)}, "
          f"整篇换了 {dr.get('replaced', 0)}"
          # 外部审计 11-02 F04: 以前按标题连上、正文其实不像的, 这晚按内容重对(挪了的一起算在后面的「挪了」里)
          + (f", 只有标题一样、正文不像 {dr['weak_title']}" if dr.get("weak_title") else "")
          + f"(挪了 {dr.get('relinked', 0)}"
          + (f", 撤回 TV 旧血缘 {dr['tv_cleared']}" if dr.get("tv_cleared") else "") + ")"
          + (f", 重对还是原来那版 {dr['kept_after_rematch']}" if dr.get("kept_after_rematch") else "")
          + (f", 原来那版取不到、明晚再核 {dr['unverifiable']}" if dr.get("unverifiable") else "")
          + (f", TV 正文是空的、没动 {dr['no_body_kept']}" if dr.get("no_body_kept") else "")
          # 外部评审 11-04 F07: 补录的帖正文后来改了(对照不动, 改后的文字记进指纹库); 017 之前补录的第一次记指纹
          + (f"; 补录的帖正文改过 {dr['ingested_text_changed']}(文字记进指纹库, 对照不动)"
             if dr.get("ingested_text_changed") else "")
          + (f"; 补录的帖第一次记指纹 {dr['ingested_seeded']}" if dr.get("ingested_seeded") else "")
          + (f"; 记指纹 {dr['fp_written']} 行" if dr.get("fp_written") else ""))
    samples = dr.get("samples") or []
    # 预演和超上限时一条不漏: 放行之前人要看全清单(review on aw#128); 改指重对的预演(AU-F02b)同样; 平时最多 10 条
    shown = samples if (out.get("dry_run") or dr.get("over_cap") or dr.get("repoint_would_move")) else samples[:10]
    for smp in shown:
        ov = "?" if smp.get("overlap") is None else smp["overlap"]
        new = (f"{smp['new_kind']} {(smp.get('new_version') or '')[:8]}".rstrip() if smp.get("new_kind") else "—")
        print(f"  ↻ {smp['note_id']}: {smp['old_kind']} {smp['old_version'][:8]} → {new} (重叠 {ov}) {smp['why']}")
    if len(samples) > len(shown):
        print(f"  …另有 {len(samples) - len(shown)} 条, 用 --dry-run 看全部")
    rc = 0
    if dr.get("over_cap"):
        print(f"  ⚠️ 正文整篇换了的有 {dr['over_cap']} 条, 超过每晚上限 {dr.get('relink_max')}: 一条都没挪, 差异已隔离。"
              f"先 `tv-sync --tv-project {tv} --write-tv --dry-run` 看清单; 都该挪就 "
              f"`TV_SYNC_RELINK_MAX={dr['over_cap']} python -m deskcore.cli tv-sync --tv-project {tv} --write-tv`"
              "(runbook §1.13)")
        rc = 1
    if dr.get("clear_error"):
        print(f"  ⚠️ 撤回 TV 旧血缘失败: {dr['clear_error']} —— 库 / RPC 出错(或 service_role 没有这个函数的 EXECUTE, 看 "
              "`doctor`)。这晚一条都没挪, 差异已隔离, 修好后下一晚会挪。")
        rc = 1
    if dr.get("clear_missed"):
        print(f"  ⚠️ {dr['clear_missed']} 条 TV 里的血缘已经不是我们写的那一对(被改过, 或 item 对不上): 没挪, 差异已隔离, "
              "到 TV 里看那一行再人工处理(runbook §1.13)。")
        rc = 1
    if dr.get("fp_error"):
        print(f"  ⚠️ 正文指纹没记上: {dr['fp_error']} —— 只是下一晚再核一遍。")
        rc = 1
    if dr.get("fp_held"):
        print(f"  {dr['fp_held']} 条改过字的差异这晚没算成, 指纹先不记, 下一晚再核、再算。")
    if dr.get("deferred") and not dr.get("clear_error"):
        print(f"  {dr['deferred']} 条整篇换了、但没开 --write-tv(撤回不了 TV 的旧血缘): 没挪, 差异已隔离, 下次带 --write-tv 跑时挪。")
    if dr.get("blocked") and any((s.get("old_kind") == "tv_lineage") for s in (dr.get("samples") or [])):
        print("  ⚠️ TV 自己带的 lineage 指着的那版和现在的正文不是一篇: 没挪(那是 TV 说的), 差异已隔离, 要人看。")
    return rc


def _doctor(core, sb, project_id: str | None) -> int:
    """把 ``core.migration_state`` 的结果排版出来, 并给出下一步。

    退出码: 有 missing / old_signature / error 时返 1 —— 让它能直接写进
    上线脚本, 而不是靠人读输出。``unprobeable`` 不影响退出码(见
    ``core.migration_state`` 的说明: 永远报红的检查等于没有检查)。
    """
    state = core.migration_state(sb)

    print("迁移状态(实测这个库, 不是照文档抄):\n")
    last = None
    for c in state["checks"]:
        if c["migration"] != last:
            print(f"  {c['migration']}")
            last = c["migration"]
        mark = _STATE_MARK.get(c["state"], "?")
        print(f"    {mark} {c['probe']:38s} {c['state']}")
        if c["state"] != "applied":
            print(f"        ↳ {c['note']}")
            print(f"        ↳ 不跑的后果: {c['impact']}")

    if state["unprobeable"]:
        print("\n探不到(PostgREST 够不着, 得自己用 SQL Editor 查):")
        for m in state["unprobeable"]:
            print(f"  ? {m}")

    # ⚠️ error 单独一段, **不能**混进"还缺这些迁移"(codex review · #63)。
    # 权限/连通性故障混进去的话, 这里会指挥人去跑一遍根本不缺的 SQL, 而上面
    # 那条 note 明明写着"不是「没跑迁移」"—— 自检工具给出互相矛盾的结论,
    # 比它不存在更坏。两者都判红, 但补救方式完全不同。
    if state.get("errors"):
        print("\n探测失败(**不是**缺迁移 —— 先查权限 / 连通性, 别急着跑 SQL):")
        for m in state["errors"]:
            print(f"  ! {m}")

    if state["missing"]:
        # 006 提前: 它是唯一一个不跑就当场坏的, 其余缺席都只是降级。按字典序
        # 打印会把它排在最后, 于是照着做的人会在"审稿按钮全报错"的状态下先跑
        # 完 002-005(其中 003 还要改数据), 而那份 runbook 写的是 006 优先。
        # 工具和文档给出不同的顺序, 人只会信工具。
        ordered = ([core.MIGRATION_RUN_FIRST]
                   if core.MIGRATION_RUN_FIRST in state["missing"] else [])
        ordered += [m for m in state["missing"] if m != core.MIGRATION_RUN_FIRST]

        denied = set(state.get("denied") or ())
        print("\n还缺这些迁移 —— **按这个顺序跑**:")
        for m in ordered:
            first = "   ← 先跑这个" if m == core.MIGRATION_RUN_FIRST else ""
            # 缺 GRANT 和缺对象长得完全不一样, 别让人对着一个"表明明在"的库
            # 反复重跑建表 SQL 找不着北。
            why = "   (表在, 缺的是 GRANT)" if m in denied else ""
            print(f"  · migrations/{m}{first}{why}")
        if core.MIGRATION_RUN_FIRST in state["missing"]:
            print("\n⚠️ 006 与其它几个不是一类: 它不跑不是降级, 是现有工作台的"
                  "「通过 / 打回」当场报错 —— 所以它排在最前面, "
                  "别让 003 那种要改数据的迁移把它挡在后面。")
    elif not state.get("errors"):
        print("\n迁移: 全部到位。")

    _print_leak(core, sb)
    if project_id:
        gap = core.backfill_gap(sb, project_id)
        print(f"\n指纹回填缺口({project_id}):")
        print(f"  应有(items × versions 的最新版) : {gap['eligible']}")
        print(f"  已回填                          : {gap['backfilled']}")
        print(f"  还差                            : {gap['todo']}")
        print(f"  指纹表这个项目共                : {gap['fingerprints_total']} 行"
              "  (含写作台 commit_drafts 写进来的, 它们不在上面的分母里)")
        if gap.get("backfill_capped_warning"):
            print(f"\n  ⚠️ {gap['backfill_capped_warning']}")
        if not gap["done"]:
            print(f"\n  → {gap['next']}")
        elif gap["eligible"] == 0:
            print("\n  ⚠️ 这个项目一条历史成稿都没有 —— 不是全新项目的话, "
                  "检查 project_id 是不是传错了。")

    return 0 if state["ok"] else 1


# ══════════════════════════════════════════════════════════════════════

def _delivery_format(core, sb, args) -> int:
    """模板写错 / default_params 解析不了: 打印原因, 退出码 1, 一个字不写。"""
    from . import delivery
    template = core.SHOW_ONLY                       # --show; --clear 不看它
    if args.set_file is not None:                   # --set "" (部署脚本里变量没设)也要去读、报读不了, 不能当成 --show
        try:
            with open(args.set_file, encoding="utf-8") as fh:
                template = json.load(fh)
        except (OSError, ValueError) as exc:
            print(f"读不了模板文件 {args.set_file}: {exc}")
            return 1
        if template is None:
            # 文件里是 JSON null: 原来和 --show 用的是同一个 None, 一个字不写还退出码 0(codex review on aw#115)
            print(f"模板没写进去: {args.set_file} 里是 null。要删掉模板用 --clear")
            return 1
    try:
        out = core.delivery_format(sb, args.project, template=template, clear=args.clear)
    except (delivery.TemplateError, core.IngestBusy) as exc:
        print(f"模板没写进去: {exc}")
        return 1
    preview = out.pop("preview", None)
    _print(out)
    locked = ((out.get("delivery") or {}).get("tags") or {}).get("locked")
    if locked:
        print("\n锁定的固定话题(写手在对话里去不掉): " + "、".join("#" + t for t in locked))
    if preview:
        print("\n── 一篇示例稿拼出来是这样 ──\n" + preview)
    return 1 if out.get("error") else 0


def _project_archive(core, sb, args) -> int:
    """项目不存在 / default_params 解析不了: 打印原因, 退出码 1, 一个字不写(同 delivery-format)。"""
    from . import delivery
    try:
        out = core.project_archive(sb, args.project, archived=not args.unarchive)
    except core.ProjectNotFound as exc:
        print(f"项目不存在: {exc}")
        return 1
    except (delivery.TemplateError, core.IngestBusy) as exc:
        print(f"没写进去: {exc}")
        return 1
    _print(out)
    if not out["changed"]:
        print("\n已经是这个状态, 没写。")
    return 0


_COMPILE_OK = ("up_to_date", "dry_run", "ok")


def _compile_rules(core, sb, args) -> int:
    """compile-rules(2026-10-20, D-121): 规则池里还没编的规则交给 Jev 编译。一个项目一行计数; 有项目没编成退出码 1。

    运维命令, 同 backfill 不要 --user(跑它的人握着 service_role key)。编一批最坏 6 分钟, ``--all`` 会跑很久 ——
    已经编过的(规则 id + sha 都没变)不再发, 所以第二次跑基本是秒回。

    整次运行共用一个 ``seen``(2026-10-20 复审): owner 的 global 规则在他每个项目的池子里, 没有它 ``--force`` 会按项目数
    重编、重付钱, ``--dry-run`` 也按项目数重复计数(真编时后面的项目命中缓存, 两边对不上)。带着它, 同一条规则同一个
    版本一次运行里最多发一次, dry-run 的「要编」合计就是真编要发的条数。

    ``--all`` 遇到读超时就停, 后面的项目不再试、列出来(2026-10-20 第二轮复审): 一个项目里读超时已经不发后面几批了, 跨项目
    原来照发 —— 每个项目各等满 RULE_COMPILE_TIMEOUT_SEC, 每一批都在 Jev 那边编完、计费, 结果没人收。Jev 慢不是哪个项目的事。"""
    from . import store
    if args.all:
        projects = store.projects_with_rules(sb)
    else:
        row = store.project_row(sb, args.project)
        if row is None:
            print(f"项目不存在: {args.project}")
            return 1
        projects = [row]
    if not projects:
        print("没有带规则的项目。")
        return 0
    bad = 0
    tot = {"pool": 0, "cached": 0, "to_compile": 0, "compiled": 0, "errors": 0}
    seen: set[tuple[str, str]] = set()
    not_tried: list[dict] = []
    for n, p in enumerate(projects):
        pid, name = str(p["id"]), p.get("name") or ""
        try:
            rep = core.compile_rules(sb, pid, force=args.force, dry_run=args.dry_run, seen=seen)
        except Exception as exc:                         # noqa: BLE001 — 一个项目坏了不拦后面的
            print(f"✗ {name} ({pid}): {type(exc).__name__}: {exc}"[:300], flush=True)
            bad += 1
            continue
        st = rep.get("status")
        ok = st in _COMPILE_OK
        bad += 0 if ok else 1
        for k in ("pool", "cached", "to_compile", "compiled"):
            tot[k] += int(rep.get(k) or 0)
        tot["errors"] += len(rep.get("errors") or [])
        print(f"{'✓' if ok else '✗'} {name} ({pid}): 池子 {rep.get('pool')} 条 · 已编过 {rep.get('cached')} · "
              f"要编 {rep.get('to_compile')} · 这次编进 {rep.get('compiled')} · 失败 {len(rep.get('errors') or [])} "
              f"[{st}] {rep.get('elapsed_ms')}ms", flush=True)
        if rep.get("same_run"):
            print(f"    · 其中 {rep['same_run']} 条(owner 的 global 规则)这次运行里前面的项目已经编过 / 数过, 不再发")
        if rep.get("verdicts"):
            print("    结论: " + " / ".join(f"{k} {v}" for k, v in sorted(rep["verdicts"].items())))
        if rep.get("detail"):
            print(f"    {rep['detail']}")
        for e in (rep.get("errors") or [])[:5]:
            print(f"    · {e.get('memory_id')}: {e.get('error')}")
        if len(rep.get("errors") or []) > 5:
            print(f"    · …还有 {len(rep['errors']) - 5} 条")
        for b in rep.get("batch_errors") or []:
            print(f"    · 整批 {b.get('rules')} 条没编成 [{b.get('status')}]: {b.get('detail')}")
        if rep.get("resent"):
            print(f"    · 没编出来的 {rep['resent']} 条拆成每次 ≤ {core.RULE_COMPILE_RESEND_CHUNK} 条重发了一次, "
                  f"又编出 {rep.get('recovered') or 0} 条")
        if rep.get("not_sent"):
            why = ("Jev 读超时, 那一批多半还在编、照样计费; Jev 恢复之后再跑一次"
                   if rep.get("stopped_by") == "timeout" else "同一个原因会把它们一样挡下")
            print(f"    · 后面 {rep['not_sent']} 条没发({why})")
        if rep.get("not_compilable"):
            print(f"    · {len(rep['not_compilable'])} 条发不了(原文超过 Jev 的上限等), 留在简报里照旧")
        if core.judge_client.JUDGE_TIMEOUT in (st, rep.get("stopped_by")):
            not_tried = projects[n + 1:]
            if not_tried:
                print(f"⏸ Jev 读超时, 后面 {len(not_tried)} 个项目这次没试(超时那批多半还在编、照样计费, 再发只是多付钱; "
                      "Jev 恢复之后再跑一次 compile-rules): "
                      + "、".join(f"{q.get('name') or ''} ({q['id']})" for q in not_tried), flush=True)
            break
    print(f"\n合计 {len(projects)} 个项目: 池子 {tot['pool']} 条 · 已编过 {tot['cached']} · 要编 {tot['to_compile']} · "
          f"这次编进 {tot['compiled']} · 失败 {tot['errors']}" + (" (dry-run, 一条没发)" if args.dry_run else "")
          + (f" · {len(not_tried)} 个项目这次没试(Jev 读超时)" if not_tried else ""))
    return 1 if bad or not_tried else 0


def _draw_report(sb, args) -> int:
    """draw-report(§5.3): 只读。台账 → 销账版本对上 TV 的情况 → 查重底稿的结论 → 发出去那几篇的评论数和标签 →
    销账那一版「标题是不是问句」的答案, 然后算表。"""
    from . import drawreport, store
    rows = store.report_ledger_rows(sb, args.days, args.project)
    if rows is None:
        print("draw-report: 台账读不到, 什么都没算")
        return 1
    vids = sorted({str(r["consumed_version_id"]) for r in rows if r.get("consumed_version_id")})
    adoption = store.desk_adoption(sb, vids)
    if adoption is None:
        print("draw-report: tv_note_links 读不到, M2 / M3 / M5 / M6 这次不算")
    snaps = store.report_snapshot_verdicts(sb, args.days, args.project)
    if snaps is None:
        print("draw-report: draft_snapshots 读不到, D1 这次不算")
    note_ids = [v["note_id"] for v in ((adoption or {}).get("by_version") or {}).values() if v.get("note_id")]
    notes = store.report_note_outcomes(sb, note_ids) if note_ids else {}
    if notes is None:
        print("draw-report: TV 笔记读不到, M5 / M6 和牌面的内容形式 / 情绪杠杆两列这次不算")
    titles = store.report_title_answers(sb, vids) if vids else {}
    if titles is None:
        print("draw-report: Jev 对稿子标题的答案读不到, 牌面的标题问句那一列这次不算")
    rep = drawreport.report(rows, adoption=adoption, snapshots=snaps, notes=notes, title_answers=titles,
                            days=args.days)
    if args.json:
        _print(rep)
    else:
        print(drawreport.format_report(rep))
    return 0


def _lesson_exposure(sb, args) -> int:
    """lesson-exposure(2026-11-15): 只读。带着曝光记录的 batch → 各自的版本 → 版本对上 TV 的情况 → 那几篇的 tier,
    然后按卡 / 按规律数。只有 id 和计数。

    W-62(2026-11-30, docs/deskcore.md §3.44): 末尾多一段「W-62 两组」(JSON 是 ``rep["w62"]``): 再读两样, 都只读、只有数 ——
    这几版发出去以后人改了多少(tv_edit_diffs 的计数列)和 check_rules / comments_for / score_comments 的调用留痕(从窗口
    开头往前多读 12 小时, 给评论按帖归组); 再查一下窗口里判过评论的那几篇帖在窗口之前判过没有(每篇帖只取第一次, 更早判过的
    整篇不进)。``--since`` / ``--until``(北京日, 两头都含)给了就按它, 不看 ``--days``。调用留痕翻页读到窗口读完; 超过
    store.REPORT_TOOL_CALL_CEILING 行时印一句没读全, 靠调用算的那几层标「不全」(Codex on aw#187)。批次那一读同样: 超过
    store.REPORT_EXPOSURE_BATCH_CEILING 个时印一句没读全, 曝光表和 W-62 两组里靠批次算的那几层标「不全」, 往下那几读
    (版本、对上 TV、笔记、改稿差异)不读了(W-62 复核 on aw#187)。

    ``--stages``(D-188 补, 12-01): 12-14 那一份项目阶段名单的本地 JSON(``{"base": [...], "own": [...]}``, 每项是写作台项目
    id 或前 8 位; 不进仓库)。给了才有「单号那组、基础阶段的项目带了同品类卡的批次」和按阶段分层; 读不了、形状不对就不跑。"""
    import pathlib

    from . import exposurereport, store
    since, until = getattr(args, "since", None), getattr(args, "until", None)
    try:
        win = exposurereport.window(days=args.days, since=since, until=until)
    except (TypeError, ValueError) as exc:
        print(f"lesson-exposure: --since / --until 要写成 YYYY-MM-DD(北京日), since 不能晚于 until ({type(exc).__name__})")
        return 2
    stages = None
    if getattr(args, "stages", None):
        try:
            stages = exposurereport.load_stages(json.loads(pathlib.Path(args.stages).read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            # 只报异常类型: 名单里是项目 id
            print('lesson-exposure: --stages 那份名单读不了, 要写成 {"base": [...], "own": [...]}, 每项是写作台项目 id '
                  f"或它的前 8 位, 同一个项目不能两边都有 ({type(exc).__name__})")
            return 2
    bceiling = store.REPORT_EXPOSURE_BATCH_CEILING
    if win["explicit"]:
        got = store.report_exposure_batches(sb, args.days, args.project, ceiling=bceiling, since=win["since_ts"],
                                            until=win["until_ts"])
    else:
        got = store.report_exposure_batches(sb, args.days, args.project, ceiling=bceiling)
    if got is None:
        print("lesson-exposure: batches 读不到, 什么都没算")
        return 1
    batches, batches_truncated = got
    if batches_truncated:
        # 翻到安全上限还没读完(W-62 复核 on aw#187): 不拿最早那一段当读全, 靠批次算的那几层这次都标「不全」, 往下那几读不读了
        print(f"lesson-exposure: 批次超过 {bceiling} 个的安全上限, 没读全; 曝光表和 W-62 两组里靠批次算的那几层"
              "(批次各几个、漏了的批次、单号带卡、探索臂、人改了多少、发出去 / 起量)这次标「不全」、不算。"
              "把窗口改小(--since / --until / --days)或者加 --project 再跑")
    known = [b["id"] for b in batches if isinstance(b.get("exposure"), dict)] if not batches_truncated else []
    versions = store.report_batch_versions(sb, known) if known else {}
    if versions is None:
        print("lesson-exposure: 批次的版本读不到, 发出去 / 起量这次不算")
    vids = sorted({v for vs in (versions or {}).values() for v in vs})
    adoption = store.desk_adoption(sb, vids) if versions is not None else None
    if versions is not None and adoption is None:
        print("lesson-exposure: tv_note_links 读不到, 发出去 / 起量这次不算")
    note_ids = [v["note_id"] for v in ((adoption or {}).get("by_version") or {}).values() if v.get("note_id")]
    notes = store.report_note_outcomes(sb, note_ids) if note_ids else {}
    if notes is None:
        print("lesson-exposure: TV 笔记读不到, 起量这次不算")
    rep = exposurereport.report(batches, versions=versions, adoption=adoption, notes=notes, days=args.days,
                                batches_truncated=batches_truncated)
    if win["explicit"]:
        rep["window"] = {"since": win["since"].isoformat(), "until": win["until"].isoformat()}
    # W-62 两组: 人改了多少只按给 / 不给 / 混了 / 开关关着那四类的批次读(上面 versions 已经读了这些批次的版本)
    w62_ids = {b["id"] for b in batches if exposurereport.batch_class(b.get("exposure")) in exposurereport.W62_OUTCOME_CLASSES}
    w62_vids = sorted({v for bid, vs in (versions or {}).items() if bid in w62_ids for v in vs})
    edits = store.report_edit_diffs(sb, w62_vids) if versions is not None else None
    if versions is not None and edits is None:
        print("lesson-exposure: tv_edit_diffs 读不到, W-62 两组里「人改了多少」这次不算")
    ceiling = store.REPORT_TOOL_CALL_CEILING
    got = store.report_tool_calls(sb, win["calls_since_ts"], win["until_ts"], exposurereport.W62_TOOLS, args.project,
                                  ceiling=ceiling)
    calls, calls_truncated = (None, False) if got is None else got
    if calls is None:
        print("lesson-exposure: 调用留痕读不到, W-62 两组里 check_rules / comments_for / score_comments 这次不算")
    elif calls_truncated:
        # 翻到安全上限还没读完(Codex on aw#187): 不拿最早那一段当读全, 靠调用算的那几层这次都标「不全」
        print(f"lesson-exposure: 调用留痕超过 {ceiling} 行的安全上限, 没读全; W-62 两组里 check_rules / "
              "comments_for / score_comments 和「双号那天给了读者数」这次标「不全」、不算。把窗口改小(--since / --until)"
              "或者加 --project 再跑")
    # 每篇帖只取第一次 score_comments: 上面只往前多读了 12 小时, 窗口里判过的那几篇再查一下更早有没有判过(没读全就不查了)
    full = calls is not None and not calls_truncated
    scored = sorted({c["meta"]["comments"]["post8"] for c in calls or ()
                     if c.get("tool") == "score_comments" and isinstance((c.get("meta") or {}).get("comments"), dict)
                     and isinstance(c["meta"]["comments"].get("post8"), str)}) if full else []
    scored_before = (store.report_scored_posts_before(sb, scored, win["since_ts"], args.project, ceiling=ceiling)
                     if full else set())
    if scored_before is None:
        print("lesson-exposure: 更早的 score_comments 留痕读不到(或超过安全上限没读全), W-62 两组里「每篇帖第一次」这次不算")
    rep["w62"] = exposurereport.w62(batches, versions, edits, calls, win["since"], win["until"],
                                    adoption=adoption, notes=notes, scored_before=scored_before,
                                    calls_truncated=calls_truncated, batches_truncated=batches_truncated,
                                    stages=stages)
    if args.json:
        _print(rep)
    else:
        print(exposurereport.format_report(rep))
        print()
        print(exposurereport.format_w62(rep["w62"]))
    return 0


# ══════════════════════════════════════════════════════════════════════
# 项目背景卡(migrations/024, docs/deskcore.md §3.47): 负责人存资料、看卡、退版本
# ══════════════════════════════════════════════════════════════════════
# 资料是客户的原文, 这几个命令的纪律:
#   · context-submit 只读本地文件, 而且**文件不许在任何 git 工作树里**(本仓和 TV 都是公开仓, 放在工作树里的资料迟早被
#     顺手 git add 进去)。打印的只有段数、字数、版本号, 没有资料的一个字;
#   · context-show 只打到屏幕上(stdout), 不写任何文件;
#   · context-list 只有状态、版本、建议的品类和计数。

REPO_ROOT = Path(__file__).resolve().parent.parent


def _inside_git_work_tree(path) -> bool:
    """这个文件在不在 git 工作树里: 本仓里面一律算在; 别处问一次 git(去掉 GIT_* 环境变量, 免得被指到别的仓)。
    没装 git 时只看本仓。"""
    import os
    import subprocess
    p = Path(path).resolve()
    try:
        p.relative_to(REPO_ROOT)
        return True
    except ValueError:
        pass
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        r = subprocess.run(["git", "-C", str(p.parent), "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and r.stdout.strip() == "true"


def _read_outside_repo(path: str, what: str) -> tuple[str | None, str | None]:
    """(文件内容, 拒的原因)。不在工作树外、读不了、不是 UTF-8 都拒; 原因里没有文件内容。"""
    p = Path(path)
    if not p.is_file():
        return None, f"{what}文件不存在: {path}"
    if _inside_git_work_tree(p):
        return None, (f"{what}文件在 git 工作树里: {path} —— 客户资料不放进任何仓库的目录(本仓和 TV 都是公开仓)。"
                      "挪到工作树外面(比如 ~/背景资料/)再跑。")
    try:
        return p.read_text(encoding="utf-8"), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"{what}文件读不了({type(exc).__name__}): {path} —— 要 UTF-8 的纯文本"


def _context_chunks(text: str, cap: int) -> list[str]:
    """一份资料按行切成每段不超过 ``cap`` 字的几段: 就是 store.context_chunks(2026-12-12 挪过去, 运营面板传的文件也用它)。"""
    from . import store
    return store.context_chunks(text, cap)


def _context_submit(core, sb, args) -> int:
    from . import priors, store
    text, why = _read_outside_repo(args.file, "资料")
    if why:
        print(why)
        return 1
    direction = ""
    if args.direction_file:
        direction, why = _read_outside_repo(args.direction_file, "方向")
        if why:
            print(why)
            return 1
    chunks = _context_chunks(text or "", store.CONTEXT_PART_MAX_CHARS)
    if not chunks:
        print("资料文件是空的, 没有存。")
        return 1
    joined = len(store.CONTEXT_PART_SEP.join(chunks))
    if len(chunks) > store.CONTEXT_PARTS_MAX or joined > store.CONTEXT_MATERIALS_MAX_CHARS:
        print(f"资料太长: 切成 {len(chunks)} 段、{joined} 字, 一版最多 {store.CONTEXT_PARTS_MAX} 段、"
              f"{store.CONTEXT_MATERIALS_MAX_CHARS} 字。一个字都没存; 删掉用不上的部分再跑。")
        return 1
    try:
        project = store.project_row(sb, args.project)
        if project is None:
            print(f"项目不存在: {args.project}")
            return 1
        hints = priors.context_category_hint(project)
        r = store.insert_context_batch(sb, args.project, chunks, direction=direction or "", source="cli",
                                       hints=hints)
        if r["duplicate"]:
            print(f"v{r['version']}: 整份资料已经在这一版里了, 没有再存({r['status']})")
            return 0
        print(f"v{r['version']}: 本次一起存入 {r['stored']} 段"
              f"(这一版共 {r['parts']} 段、{r['total_chars']} 字, 其中 {r['carried']} 段是上一版带过来的)")
        if direction and direction.strip():
            print(f"策略方向({len(direction.strip())} 字)记下了")
        if r.get("dropped"):
            print(f"   ⚠️ 上一版带过来的资料里最早的 {r['dropped']} 段这一版没带上。"
                  "里面有还要用的内容, 请和这次的资料并成一份再存。")
    except store.ContextInputError as exc:
        print(f"没存: {exc}")
        return 1
    except store.ContextBusy as exc:
        print(f"没存: {exc}")
        return 1
    except Exception as exc:                            # noqa: BLE001
        if store.context_table_missing(exc):
            print("表还没建: 先在 SQL Editor 跑 migrations/024_project_context.sql")
            return 1
        raise
    print(f"最后一段进来 {store.CONTEXT_DEBOUNCE_SEC} 秒之后, 三省六部的 worker 会把这一版整理成卡(几分钟); "
          "context-show 看, context-list 看状态。")
    return 0


def _context_show(core, sb, args) -> int:
    from . import context, store
    try:
        row = store.context_row(sb, args.project, args.version, with_materials=True)
    except Exception as exc:                            # noqa: BLE001
        if store.context_table_missing(exc):
            print("表还没建: 先在 SQL Editor 跑 migrations/024_project_context.sql")
            return 1
        raise
    materials = row.pop("materials", None) if row else None     # 只拿来核出处(同简报), 不打印
    if row is None:
        print("没有这一版。" if args.version is not None else "这个项目还没有整理好的背景卡(context-list 看各版状态)。")
        return 1
    card = row.get("card")
    d = context.describe(card) if card is not None else {"valid": False}
    print(f"v{row.get('version')}  {row.get('status')}  品类 {d.get('category') or '-'}({d.get('basis') or '-'})"
          f"  事实 {d.get('facts', 0)}  红线 {d.get('red_lines', 0)}  方向 {d.get('directions', 0)}"
          f"  资料没写的 {d.get('gaps', 0)}  整理好 {row.get('ready_at') or '-'}")
    if card is None:
        print(f"还没有卡(失败类别: {row.get('error_class') or '-'})")
        return 0
    if args.json:
        _print(card)
    problems = context.validate(card, materials=materials)
    if problems:
        print("⚠️ 这张卡不合格, 简报里不会带它(fail closed): " + ", ".join(problems[:20]))
    else:
        text = context.render(card, args.level, version=row.get("version"), built_at=row.get("ready_at"),
                              materials=materials)
        print(f"\n── {args.level} 版({len(text or '')} 字, 上限 {context.CAPS[args.level]}) ──\n{text}")
    for key in ("review", "run"):
        if row.get(key):
            print(f"\n{key}: " + json.dumps(row[key], ensure_ascii=False, default=str))
    return 0


def _context_list(core, sb, args) -> int:
    from . import context, store
    try:
        rows = store.list_contexts(sb, args.project, limit=args.limit)
        counts = store.context_counts(sb) if not args.project else None
    except Exception as exc:                            # noqa: BLE001
        if store.context_table_missing(exc):
            print("表还没建: 先在 SQL Editor 跑 migrations/024_project_context.sql")
            return 1
        raise
    if counts:
        print("各状态: " + "  ".join(f"{k} {v}" for k, v in counts["by_status"].items())
              + f"  有整理好的卡的项目 {counts['projects_ready']} 个")
    for r in rows:
        d = context.describe(r.get("card")) if r.get("card") is not None else {}
        parts = r.get("parts") if isinstance(r.get("parts"), list) else []
        chars = sum(int(p.get("chars") or 0) for p in parts if isinstance(p, dict))
        cat = d.get("category") or "-"
        print(f"{r.get('project_id')}  v{r.get('version')}  {r.get('status'):8s}  品类 {cat}({d.get('basis') or '-'})"
              f"{'' if d.get('valid', True) else ' 卡不合格'}  {len(parts)} 段 {chars} 字"
              f"  建于 {str(r.get('created_at') or '')[:16]}  {r.get('error_class') or ''}".rstrip())
    if not rows:
        print("还没有任何一版。")
    return 0


def _context_retire(core, sb, args) -> int:
    from . import store
    try:
        out = store.retire_context(sb, args.project, args.version)
    except Exception as exc:                            # noqa: BLE001
        if store.context_table_missing(exc):
            print("表还没建: 先在 SQL Editor 跑 migrations/024_project_context.sql")
            return 1
        raise
    if out is None:
        print(f"没退: v{args.version} 不存在、已经退掉了, 或者刚被改了状态(context-list 看一眼)。")
        return 1
    print(f"v{out['version']} 退掉了(原来是 {out['was']})。简报最多十分钟后改用上一版整理好的卡(没有就不带卡)。")
    return 0


# ══════════════════════════════════════════════════════════════════════
# 行业知识库(migrations/029, docs/deskcore.md §3.60, D-238): 负责人导入 / 导出 / 查看 / 订阅 / 退役
# ══════════════════════════════════════════════════════════════════════
# 条目文件是 docs/knowledge-pack-template.md 那种 Markdown 模板, 和背景卡资料同一条纪律: **文件不许在任何 git 工作树里**
# (本仓和 TV 都是公开仓; 条目里可能有客户专家给的方法论)。knowledge-check 不连库, 给写条目的人自查。

def _knowledge_file(path: str):
    """(包头, 条目, 问题清单) 或 (None, [], [拒的原因])。"""
    from . import knowledge
    text, why = _read_outside_repo(path, "知识包")
    if why:
        return None, [], [why]
    return knowledge.parse_markdown(text or "")


def _print_knowledge_problems(problems: list[str], limit: int = 40) -> None:
    print(f"有 {len(problems)} 处要改, 一条都没导入:")
    for p in problems[:limit]:
        print(f"  · {p}")
    if len(problems) > limit:
        print(f"  …另有 {len(problems) - limit} 处没列出来")
    print("每处是「条目 key.字段:问题」或「第几行:问题」; 写法见 docs/knowledge-pack-template.md。")


def _knowledge_check(args) -> int:
    from . import knowledge
    pack, entries, problems = _knowledge_file(args.file)
    if problems:
        _print_knowledge_problems(problems)
        return 1
    by_status = {s: sum(1 for e in entries if e["status"] == s) for s in knowledge.STATUSES}
    print(f"{pack['pack']}（{pack['title']}）: {len(entries)} 条都合格 —— 已核 {by_status['reviewed']}、"
          f"待核 {by_status['draft']}、退役 {by_status['retired']}。只有「已核」的会给写手模型。")
    return 0


def _knowledge_import(core, sb, args) -> int:
    from . import knowledge
    pack, entries, problems = _knowledge_file(args.file)
    if problems:
        _print_knowledge_problems(problems)
        return 1
    try:
        r = knowledge.import_pack(sb, pack, entries, dry_run=args.dry_run, by=_knowledge_by(args.by))
    except Exception as exc:                            # noqa: BLE001
        if knowledge.table_missing(exc):
            print("表还没建: 先在 SQL Editor 跑 migrations/029_knowledge.sql")
            return 1
        raise
    head = "空跑(没写库)" if args.dry_run else "导入完了"
    st = r["by_status"]
    print(f"{head}: {pack['pack']}（{pack['title']}）文件里 {len(entries)} 条 —— 新增 {r['new']}、改了 {r['changed']}、"
          f"没变 {r['same']}; 已核 {st['reviewed']}、待核 {st['draft']}、退役 {st['retired']}。")
    if r["absent"]:
        print(f"   库里有、文件里没有的 {r['absent']} 条没动(要退用 knowledge-retire)。")
    if not args.dry_run:
        print("写作台最多一分钟后用上新核过的条目(开关 DESKCORE_KNOWLEDGE=1、项目订了这个包才给写手模型)。"
              "待核的在运营面板「行业知识」页上有人核过才给。")
    return 0


def _knowledge_by(raw) -> str:
    """--by 的名字(记进 updated_by 和版本表): 空白并成一个、最多 20 字; 没给就是「导入」。"""
    from . import knowledge
    name = " ".join(str(raw or "").split())[:knowledge.REVIEWER_MAX]
    return name or knowledge.IMPORT_BY


def _knowledge_export(core, sb, args) -> int:
    """导出一个包(全部状态)成模板文本, 打到屏幕上(重定向到工作树外的文件去改, 改完再 knowledge-import)。"""
    from . import knowledge
    try:
        head = knowledge.read_pack(sb, args.pack)
        if head is None:
            print(f"没有这个包: {args.pack}")
            return 1
        entries = knowledge.read_entries(sb, args.pack, statuses=knowledge.STATUSES)
    except Exception as exc:                            # noqa: BLE001
        if knowledge.table_missing(exc):
            print("表还没建: 先在 SQL Editor 跑 migrations/029_knowledge.sql")
            return 1
        raise
    print(knowledge.dump_markdown(head, entries))
    return 0


def _knowledge_list(core, sb, args) -> int:
    from . import knowledge
    try:
        rows = knowledge.counts(sb, args.pack)
    except Exception as exc:                            # noqa: BLE001
        if knowledge.table_missing(exc):
            print("表还没建: 先在 SQL Editor 跑 migrations/029_knowledge.sql")
            return 1
        raise
    if not rows:
        print("还没有知识包。" if not args.pack else f"没有这个包: {args.pack}")
        return 0
    for r in rows:
        st = r["by_status"]
        kinds = "、".join(f"{k} {n}" for k, n in sorted(r["by_kind"].items(), key=lambda x: -x[1])) or "—"
        print(f"{r['pack']}（{r['title']}）: 已核 {st['reviewed']}、待核 {st['draft']}、退役 {st['retired']}; "
              f"已核的按类型: {kinds}")
    print(f"开关 {knowledge.KNOWLEDGE_ENV}: {'开' if knowledge.knowledge_on() else '关'}(这一台机器上的环境变量; "
          "线上看 /health 的 config.knowledge.on)")
    return 0


def _knowledge_subscribe(core, sb, args) -> int:
    """项目订 / 退一个包: 改 projects.default_params.knowledge_packs(别的键原样)。锁没等到: 说一句, 退出码 1, 一个字不写。"""
    from . import knowledge, store
    if not knowledge.PACK_RE.match(args.pack or ""):
        print(f"包代号不对: {args.pack}(小写字母开头, 只有小写字母、数字和下划线)")
        return 1
    project = store.project_row(sb, args.project)
    if project is None:
        print(f"项目不存在: {args.project}")
        return 1
    try:
        with core.params_write_lock(sb, args.project):   # 拿到了再读一次, 在最新的那份上换自己这个键
            return _knowledge_subscribe_locked(sb, args, store.project_row(sb, args.project) or project)
    except core.IngestBusy as exc:
        print(f"没改: {exc}")
        return 1


def _knowledge_subscribe_locked(sb, args, project: dict) -> int:
    """``knowledge-subscribe`` 拿到锁之后的那一段: ``project`` 是锁里刚读的项目行。"""
    import json as _json
    from . import delivery, knowledge, store
    try:
        params = delivery.parse_params(project.get("default_params"))
    except delivery.TemplateError as exc:
        print(f"没改: 这个项目的 default_params 读不出来({exc})")
        return 1
    packs = knowledge.project_packs(project)
    if args.off:
        if args.pack not in packs:
            print(f"没改: 这个项目本来就没订 {args.pack}(现在订的: {'、'.join(packs) or '无'})")
            return 0
        packs = [p for p in packs if p != args.pack]
    else:
        if args.pack in packs:
            print(f"没改: 已经订了 {args.pack}(现在订的: {'、'.join(packs)})")
            return 0
        if len(packs) >= knowledge.PROJECT_PACKS_MAX:
            print(f"没改: 一个项目最多订 {knowledge.PROJECT_PACKS_MAX} 个包")
            return 1
        try:
            if knowledge.read_pack(sb, args.pack) is None:
                print(f"没改: 库里还没有 {args.pack} 这个包(先 knowledge-import)")
                return 1
        except Exception as exc:                        # noqa: BLE001
            if knowledge.table_missing(exc):
                print("表还没建: 先在 SQL Editor 跑 migrations/029_knowledge.sql")
                return 1
            raise
        packs = packs + [args.pack]
    store.set_project_default_params(sb, args.project,
                                     _json.dumps(knowledge.with_packs(params, packs), ensure_ascii=False))
    print(f"{project.get('name') or args.project[:8]}: 现在订的知识包 {'、'.join(packs) or '无'}"
          "(写手那边下一次写就生效)。")
    return 0


def _knowledge_retire(core, sb, args) -> int:
    from . import knowledge
    try:
        ok = knowledge.retire_entry(sb, args.pack, args.key, by=_knowledge_by(args.by))
    except Exception as exc:                            # noqa: BLE001
        if knowledge.table_missing(exc):
            print("表还没建: 先在 SQL Editor 跑 migrations/029_knowledge.sql")
            return 1
        raise
    if not ok:
        print(f"没退: {args.pack} 里没有 {args.key}, 或者已经退掉了。")
        return 1
    print(f"{args.pack} / {args.key} 退掉了(不删), 写手模型最多一分钟后看不到它。")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="deskcore", description="写作台内核 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("selftest", help="不连库验查重/发牌/词表")
    sub.add_parser("health", help="回显配置与依赖可用性")

    # 协议正文的主副本在技能文件里(进系统提示, 整场对话都在模型眼前), 源文件是
    # deskcore/protocol.md。改了源文件就跑这个把正文接进 SKILL.md; --check 只比
    # 不写, 给 CI 用。为什么不让 get_protocol 每次下发正文: 见 tools.get_protocol。
    p = sub.add_parser("sync-skill",
                       help="把 protocol.md 接进 skills/…/SKILL.md(不连库)")
    p.add_argument("--check", action="store_true",
                   help="只检查两边是否一致, 不一致退出码 1, 不写文件")

    # doctor 也是运维命令(同 backfill/reembed), 所以没有 --user。它只读,
    # 且不碰任何具体项目的内容 —— 传 --project 时只数条数, 不看正文。
    p = sub.add_parser(
        "doctor",
        help="上线前自检: 这个库跑到第几个迁移了, 缺的那些各自会怎样")
    p.add_argument("--project", default=None,
                   help="附带报这个项目的指纹回填缺口(与 backfill 同口径)")

    # ⚠️ 审计 COR-015 之后, 凡是走 MCP 工具那条路的子命令都要 --user: 归属校验
    # 在 core 层, CLI 和 MCP 走的是同一个函数, 不带身份一样会被拒。
    # backfill / reembed **刻意不要** —— 它们不是工具, 是运维命令, 跑它们的人
    # 手里已经握着 service_role key(等价于直连库), 在这儿加一道校验只会挡住
    # "帮同事补一下指纹"这类正当操作, 换不到任何隔离(能跑 CLI 的人本来就能
    # psql)。安全边界在 MCP/REST 那一面, 不在这儿。
    # W-76: 归属按团队核(core.assert_project_access 用 team_id, 没有才用 user_id), user_id 只管「谁」(抽牌、个人层规则)。
    # 工具层分开传这两个; CLI 原来只有 --user, 团队项目只能把团队 id 当 --user 传, draw 抽的牌就记到了没有人的身份上。
    team_help = ("项目归属按哪个团队核(projects.owner_id), 默认同 --user。团队项目: 写手个人 id 给 --user、"
                 "团队 id 给 --team")
    p = sub.add_parser("projects", help="列项目(仅 --team 名下, 没给 --team 时看 --user)")
    p.add_argument("--user", required=True)
    p.add_argument("--team", default=None, help=team_help)
    p.add_argument("--include-archived", action="store_true",
                   help="归档的项目也列出来(带 archived: true); 默认不列, 同 list_projects")

    p = sub.add_parser("open", help="打开项目, 打印完整写作简报")
    p.add_argument("--project", required=True)
    p.add_argument("--tactic", default="")
    p.add_argument("--topic", default="")
    p.add_argument("--user", required=True)
    p.add_argument("--team", default=None, help=team_help)

    p = sub.add_parser("draw", help="发牌(⚠️ 真写生产台账 angle_ledger, 牌记在 --user 名下, 同 draw_angles 工具)")
    p.add_argument("--project", required=True)
    p.add_argument("-n", type=int, default=10)
    p.add_argument("--avoid-days", type=int, default=30)
    p.add_argument("--user", required=True,
                   help="抽牌的人(写进台账 drawn_by, 算进他的未存档 / 欠账); 团队项目传写手个人 id、团队 id 给 --team")
    p.add_argument("--team", default=None, help=team_help)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--block", action="store_true", help="只打印可贴进 prompt 的坐标块")

    p = sub.add_parser("backfill", help="把历史成稿补进指纹库(部署时必跑一次)")
    p.add_argument("--project", required=True)
    p.add_argument("--no-embeddings", action="store_true",
                   help="只写确定性指纹(开头 + 四字串), 不算标题向量")

    p = sub.add_parser("reembed",
                       help="给指纹库里【缺标题向量】的行补向量(欠费恢复后跑)")
    p.add_argument("--project", required=True)

    p = sub.add_parser(
        "recompute-fingerprints",
        help="按当前 normalize 口径重算确定性指纹(**只在改了 normalize 之后跑**)")
    p.add_argument("--project", required=True)

    # ⚠️ 这不是从零新建的能力, 也不是给「新规则没向量」兜底的 ——
    # **新规则本来就有向量**: db.upsert_memory 在写入时就算(db.py:1748),
    # 所以走 record_rule 记的规则不会缺。这个命令只管**存量**:
    #   · 2026-08-28 用裸 SQL 灌的 66 条技艺库种子(绕过了 upsert_memory)
    #   · 更早那批建于 embedding 这段代码之前 / 当时没配 GOOGLE_API_KEY 的
    # 比 ``reembed_my_rules`` 工具(一次最多 50 条)多三件事: 翻页 / 停滞检测 / 非零退出码(能脚本化)。(codex review · PR #73)
    p = sub.add_parser(
        "reembed-rules",
        help="给【规则】补向量 —— soft 规则的相关性过滤靠它才有意义")
    p.add_argument("--user", required=True,
                   help="给谁补。规则按 user_id 归属, 一次只补一个人")
    p.add_argument("--batch", type=int, default=50,
                   help="每轮补多少条(默认 50, 与 db 那侧的上限一致)")
    p.add_argument("--max-rounds", type=int, default=40,
                   help="最多转多少轮 —— 停滞保护, 见下面那段")

    p = sub.add_parser("check", help="查重")
    p.add_argument("--project", required=True)
    p.add_argument("--user", required=True)
    p.add_argument("--team", default=None, help=team_help)
    p.add_argument("--file", required=True,
                   help='JSON 文件: [{"title": "...", "body": "..."}, ...]')

    # 09-11 起 78% 的稿子没走 commit_drafts, 已经发出去了但指纹库不知道它们 ——
    # 下一批查重看不见, 于是同样的句子被再写一遍。这个命令把它们从飞书表读回来
    # 补进库, **不过闸**(已发生的事实, 拦它没有意义)。认两种表: export_drafts
    # 导出的形状(「内容」+ lineage 列, 带 version_id 的行跳过), 或「标题」「正文」
    # 两列。见 deskcore/ingest.py。
    p = sub.add_parser("ingest", help="把已发未入库的稿子从飞书表补进指纹库(不过闸)")
    p.add_argument("--project", required=True)
    p.add_argument("--user", required=True, help="这批稿子的作者(写手个人 id); 团队项目的归属给 --team, 默认同 --user")
    p.add_argument("--team", default=None, help=team_help)
    p.add_argument("--xlsx", required=True)
    p.add_argument("--sheet", default=None)
    p.add_argument("--title-col", default=None)
    p.add_argument("--body-col", default=None)
    p.add_argument("--source", default=None,
                   help="记到 batches.params.file 的出处标签, 默认用文件名")
    p.add_argument("--dry-run", action="store_true", help="只解析、只数, 不写库")

    # TV 对照(migrations/009): TV 的笔记按内容对到写作台的版本, 对不上的补录。
    # 运营不用做任何事 —— 见 core.tv_sync 与 deskcore/tvlink.py 的说明。
    p = sub.add_parser("tv-map", help="TV 项目 ↔ 写作台项目的对照表")
    p.add_argument("action", choices=["list", "add"])
    p.add_argument("--tv-project", default=None, help="TV 的 project_id, 如 SPX_phase1")
    p.add_argument("--project", default=None, help="写作台项目 uuid")
    p.add_argument("--ingest-target", action="store_true",
                   help="对不上的笔记补录进这个写作台项目(每个 TV 项目只能有一个)")
    p.add_argument("--note", default="")
    p = sub.add_parser("tv-sync", help="把 TV 的笔记对到写作台的版本, 对不上的补进指纹库")
    p.add_argument("--tv-project", default=None)
    p.add_argument("--all", action="store_true", help="tv_project_map 里的全部 TV 项目")
    p.add_argument("--since", default=None, help="只看 TV 里这个时间之后进的笔记(ISO)")
    p.add_argument("--rematch", action="store_true",
                   help="已对上的也按内容重新对一遍(我们自己写回 TV 的 lineage 不算证据; ingested 和人定过的不动; "
                        "挪走要 --write-tv, 受 TV_SYNC_RELINK_MAX 限)")
    p.add_argument("--write-tv", action="store_true",
                   help="把对照写回 TV 的 source_autowriter_* 列(只填空的; 先跟 TV 打招呼)")
    p.add_argument("--dry-run", action="store_true", help="全部算、一行不写")
    p.add_argument("--gate-all", action="store_true",
                   help="回流闸(最后一步)不看发布时间, 把这个 TV 项目的对照全部重判一遍(平时只判近 60 天的、没判过的、"
                        "上一晚是 hold / unsure 的; 没判过的本来就都会判, 所以第一晚不用带它)")
    p.add_argument("--rescore-misses", action="store_true",
                   help="不同步: 只给对不上的旧对照(ingested / unmatched, score 为空)补上分数, 只写 score 一列"
                        "(一次性; --dry-run 只算不写)")
    p.add_argument("--rescore-days", type=int, default=None,
                   help="配 --rescore-misses: 只补发布时间在近这么多天里的(不给就是全部)")
    p.add_argument("--recheck-repointed", choices=["off", "dry", "apply"], default=None,
                   help="AU-F02b: TV 里改指过的笔记, 改指之前配上的对照按现在的正文重对一次。dry 只报会挪哪几条(不给时按环境变量 "
                        "TV_SYNC_RECHECK_REPOINTED, 再没有就是 dry); apply 挪(按内容的要 --write-tv, 受 TV_SYNC_RELINK_MAX 限); "
                        "off 不读 audit_log")
    # 交付版式(2026-10-20): 模板存在 projects.default_params.delivery, score_drafts 存完档按它拼整批交付稿。
    # 运维命令, 同 backfill 不要 --user; 写手那边没有对应的工具 —— 版式是项目定的, 不该在对话里被模型改掉。只有话题那一块的
    # content / fixed 2026-11-28 起写手能在对话里改(set_delivery_tags, §3.41); tags.locked 锁住的固定话题写手去不掉, 只在这里设。
    # 字段说明见 deskcore/delivery.py 与 docs/deskcore.md §3.9。
    p = sub.add_parser("delivery-format", help="看 / 设 / 清项目的交付版式模板(写之前先校验)")
    p.add_argument("--project", required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--show", action="store_true", help="打印现在的模板和一篇示例稿拼出来的样子")
    g.add_argument("--set", dest="set_file", default=None, help="JSON 文件: 模板对象本身")
    g.add_argument("--clear", action="store_true", help="删掉模板(score_drafts 不再带 delivery)")

    # 导出到飞书的目标表(2026-12-02, deskcore/feishuexport.py, docs/deskcore.md §3.45): 存在 projects.default_params.feishu_export,
    # 不加迁移。运维命令, 同 delivery-format 不要 --user; 写手那边没有对应的工具 —— 导到哪张表是负责人定的。
    p = sub.add_parser("export-target", help="看 / 设 / 清 / 只读核查项目导出到飞书的目标表(export_to_feishu 用)")
    p.add_argument("--project", default=None, help="写作台项目 uuid(--audit --all 时可省)")
    p.add_argument("--all", action="store_true", help="配 --audit: 只读汇总全部已配置飞书导出目标(脱敏代号)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--show", action="store_true", help="打印现在的导出目标(表标识打码)")
    g.add_argument("--set", dest="set_table", default=None,
                   help="目标数据表: 打开它时浏览器地址栏那一串(…/base/xxx?table=tblxxx), 或 app_token:table_id")
    g.add_argument("--clear", action="store_true", help="删掉导出目标(写手再说导出会被告知找负责人)")
    g.add_argument("--audit", action="store_true", help="只读核查导出目标配置与对外视图状态(默认离线不连飞书)")
    p.add_argument("--content-column", default=None, help="配 --set: 正文写进表里的哪一列(列名, 逐字相同)")
    p.add_argument("--probe-feishu", action="store_true",
                   help="配 --audit: 在已授权前提下只读查询飞书列与视图(绝不建列、改视图或写行)")
    sub.add_parser("export-audit",
                   help="只读巡检: 未配飞书导出目标的活跃项目 + DESKCORE_KEYS 短指纹/撰稿人名字(0 元)")

    # D-232 W2: 规则池只读体检(0 模型费用): 重复/近似聚类 + 四类冲突 + 可归档 memory_id 建议。
    p = sub.add_parser("rule-audit", help="规则池只读体检(0 模型费用): 重复聚类 / max_len·禁必词·是非题·硬软层冲突 / 归档建议")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--project", default=None, help="只看这一个写作台项目 uuid(输出只带项目短号, 不打印名字/品牌)")
    g.add_argument("--all", action="store_true", help="全部有规则的项目")
    p.add_argument("--json", action="store_true", help="输出机器可读 JSON")

    # D-232 W3/W4: 活跃写稿项目齐套巡检(背景卡 + 飞书导出 + 规则池; 覆盖未入 tv_project_map 的野生活跃项目)
    p = sub.add_parser("desk-readiness", help="只读齐套巡检(近 N 天活跃写稿项目的背景卡状态 + 飞书导出配置 + 规则池条数, 脱敏)")
    p.add_argument("--days", type=int, default=14, help="回看天数(默认 14)")
    p.add_argument("--json", action="store_true", help="输出机器可读 JSON")

    # D-232 W6: 飞轮业务结果 Cohort 统计(只读, 0 模型调用): 当期交付质量 / 成熟窗口回流与改稿 / T+7 表现
    p = sub.add_parser("flywheel-outcomes",
                       help="飞轮业务结果 Cohort 统计(只读, 0 模型调用): 当周交付质量 + T-21~T-7 成熟窗口回流/改稿 + T+7 表现")
    p.add_argument("--days", type=int, default=28,
                   help="当期窗口天数上限(当期最多看 7 天, 只有小于 7 才起作用; 成熟窗口固定 14 天、由 --lag-days 定; 默认 28)")
    p.add_argument("--lag-days", dest="lag_days", type=int, default=7, help="发布滞后天数(成熟窗口上界, 默认 7)")
    p.add_argument("--json", action="store_true", help="输出机器可读 JSON")

    # 归档(2026-10-30 发布收尾): 标记存在 projects.default_params.archived, 不加迁移; 什么都不自动写它, 只有这个命令。
    # 归档的项目 list_projects 默认不列、跨项目检查不拿它比; open_project 照开, 只多一句让模型跟用户确认是不是这个项目。
    # 运维命令, 同 delivery-format 不要 --user; 写手那边没有对应的工具 —— 哪些项目不用了是负责人定的。
    p = sub.add_parser("project-archive", help="把项目标成归档 / 撤销归档(--unarchive)")
    p.add_argument("--project", required=True)
    p.add_argument("--unarchive", action="store_true", help="撤销归档(删掉标记)")

    # 规则编译(2026-10-20, D-121): 规则交给 Jev 编成写后检查, 结果按 (规则 id, sha) 缓存进 rule_compiles。
    # open_project / record_rule / check_rules 会在后台自己补编; 这个命令给上线时补一遍、或者 Jev 那边改了编译之后 --force。
    p = sub.add_parser("compile-rules", help="把规则交给 Jev 编成写后检查(check_rules 用), 已编过的不再发")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--project", default=None)
    g.add_argument("--all", action="store_true", help="全部带规则的项目(有项目规则的, 加上 owner 有 global 规则的)")
    p.add_argument("--force", action="store_true", help="已经编过的也重编、覆盖(花钱; 只在 Jev 改了编译之后用)")
    p.add_argument("--dry-run", action="store_true", help="只数要编几条, 一条不发")

    p = sub.add_parser("tv-resolve",
                       help="人看过 tv-sync 报的「分不出」之后落判定(目前只有: 对不上, 按正文补录)")
    p.add_argument("--note", required=True, help="tv_note_links.note_id")
    p.add_argument("--ingest", action="store_true", help="判定为对不上, 把 TV 的正文补进指纹库")

    # 发牌 v2 的先验(angle cards v2 §5.6): 运维命令, 只读, 同 doctor 不要 --user。
    p = sub.add_parser("angle-prior",
                       help="发牌 v2 的先验: 打印项目的 Profile 和 π 表; --backtest 跑上线前的回测闸(只读)")
    p.add_argument("--project", default=None, help="写作台项目 uuid(打印它的 Profile)")
    p.add_argument("--backtest", action="store_true", help="前 10 天训练 / 第 14 天起预测, 两道闸 + rank 变体")
    p.add_argument("--cells", default=None,
                   help="离线回测: scripts/sql/angle_priors_export.sql 第一段导出的 JSON(不连库)")
    p.add_argument("--mix", default=None, help="离线回测时项目的起止日期(第二段导出的 JSON); 不给就没有品牌层")
    p.add_argument("--wait", type=float, default=120.0, help="--project 时最多等先验建好的秒数")
    p.add_argument("--json", action="store_true")

    # 发牌 v2 的模拟(angle cards v2 §5.6): 运维命令, 假台账、不写库, 同 angle-prior 不要 --user。
    p = sub.add_parser("angle-sim", help="发牌 v2 的模拟: 假台账按天发牌, 5 张/天判上线闸、10 张/天只报数(不写库)")
    p.add_argument("--project", default=None,
                   help="写作台项目 uuid(现读 Profile, 只读), 或 vendored 快照里的 TV 项目号(不连库)")
    p.add_argument("--profile", default=None, help="Profile 的 JSON 文件(angle-prior --json 的输出; 不连库)")
    p.add_argument("--days", type=int, default=28)
    p.add_argument("--per-day", dest="per_day", type=int, default=5)
    p.add_argument("--seeds", type=int, default=5, help="跑几个 seed 取平均(0..seeds-1)")
    p.add_argument("--wait", type=float, default=120.0, help="现读 Profile 时最多等先验建好的秒数")
    p.add_argument("--json", action="store_true")

    # 发牌 v2 的读数(angle cards v2 §5.3): 运维命令, 只读, 同 angle-prior 不要 --user。
    p = sub.add_parser("draw-report", help="发牌 v2 的读数: 来源 × 项目 × 周的写了 / 发了 / 留着 / 撞车, MH 比较与健康(只读)")
    p.add_argument("--days", type=int, default=28)
    p.add_argument("--project", default=None, help="只看这一个写作台项目(uuid); 不给就全部")
    p.add_argument("--json", action="store_true")

    # 经验卡的曝光读数(2026-11-15): 运维命令, 只读, 同 draw-report 不要 --user。
    p = sub.add_parser("lesson-exposure",
                       help="每张经验卡 / 每条规律被几批稿子看到过、那几批发出去几篇、几篇起量, 末尾一段 W-62 两组"
                            "(只读, 只有计数; 是曝光不是归因)")
    p.add_argument("--days", type=int, default=90)
    p.add_argument("--since", default=None, help="W-62 周报的窗口开头, 北京日 YYYY-MM-DD(含); 给了就不看 --days")
    p.add_argument("--until", default=None, help="窗口结尾, 北京日 YYYY-MM-DD(含); 不给是今天")
    p.add_argument("--project", default=None, help="只看这一个写作台项目(uuid); 不给就全部")
    p.add_argument("--stages", default=None,
                   help='12-14 那一份项目阶段名单(本地 JSON: {"base": [...], "own": [...]}, 项目 id 或前 8 位); '
                        "给了才按阶段分层")
    p.add_argument("--json", action="store_true")

    # 项目背景卡(migrations/024, §3.47): 运维命令, 同 delivery-format 不要 --user。资料只从本地文件读, 文件不许在 git 工作树里
    p = sub.add_parser("context-submit", help="存一份资料成项目背景卡的一版, 等三省六部整理(只打印段数和字数)")
    p.add_argument("--project", required=True)
    p.add_argument("--file", required=True, help="资料: UTF-8 纯文本, 放在任何 git 工作树外面")
    p.add_argument("--direction-file", default=None, help="策略方向(可选), 同样放在工作树外面")
    p = sub.add_parser("context-show", help="打印一版背景卡(只打到屏幕上); 不给 --version 是简报现在用的那一版")
    p.add_argument("--project", required=True)
    p.add_argument("--version", type=int, default=None)
    p.add_argument("--level", choices=("full", "compact", "show"), default="show")
    p.add_argument("--json", action="store_true", help="另外打印卡的 JSON 原样")
    p = sub.add_parser("context-list", help="背景卡各版的状态、版本、建议的品类(没有资料的字)")
    p.add_argument("--project", default=None)
    p.add_argument("--limit", type=int, default=50)
    p = sub.add_parser("context-retire", help="退掉一版背景卡(简报回到上一版整理好的; 不删)")
    p.add_argument("--project", required=True)
    p.add_argument("--version", type=int, required=True)

    # 行业知识库(migrations/029, §3.60): 运维命令, 不要 --user。条目文件只从工作树外读; knowledge-check 不连库
    p = sub.add_parser("knowledge-check", help="只检查一份知识包文件写得对不对(不连库)")
    p.add_argument("--file", required=True, help="知识包文件(docs/knowledge-pack-template.md 的格式), 放在任何 git 工作树外面")
    p = sub.add_parser("knowledge-import", help="导入一份知识包文件(全部合格才写; 只有「已核」的给写手模型)")
    p.add_argument("--file", required=True, help="知识包文件, 放在任何 git 工作树外面")
    p.add_argument("--dry-run", action="store_true", help="只数会新增、改动几条, 不写库")
    p.add_argument("--by", default="", help="记成谁导入的(最多 20 字; 不给就是「导入」)")
    p = sub.add_parser("knowledge-export", help="把一个包(全部状态)导出成模板文本, 打到屏幕上")
    p.add_argument("--pack", required=True)
    p = sub.add_parser("knowledge-list", help="各知识包的条数(按状态、类型; 没有条目的字)")
    p.add_argument("--pack", default=None)
    p = sub.add_parser("knowledge-subscribe", help="项目订 / 退一个知识包")
    p.add_argument("--project", required=True)
    p.add_argument("--pack", required=True)
    p.add_argument("--off", action="store_true", help="退订")
    p = sub.add_parser("knowledge-retire", help="退掉一条知识(不删)")
    p.add_argument("--pack", required=True)
    p.add_argument("--key", required=True)
    p.add_argument("--by", default="", help="记成谁退的(最多 20 字; 不给就是「导入」)")

    args = ap.parse_args(argv)
    # 命令行起的都没有 HTTP 调用方: 这期间建的 batch(ingest、每晚 tv-sync 的补录)记成 server_job(clientmark, docs/deskcore.md
    # §3.37)。进程级的默认、退出时还原 —— tv-sync 起的线程池拿不到 contextvar; 用例里连着调几次 main 也串不了
    from . import clientmark
    with clientmark.process_default(clientmark.SERVER_JOB):
        return _dispatch(ap, args)


def _rule_audit(core, sb, args) -> int:
    """D-232 W2: ``rule-audit [--project <uuid> | --all] [--json]`` — 只读规则池体检, 0 模型费用。

    规则池取实际的 shared_memories(硬约束 + 方向闸之前的全部 soft? 这里要体检整个池子: 直接用 shared_memories
    的 hard + soft 全量, 不按单次简报的方向闸/封顶裁), 编译结果按 (id, sha) 从 rule_compiles 读; 输出只带项目短号
    与规则 memory_id / 固定冲突类型 / 脱敏说明, 不带项目名、品牌或规则原文。"""
    from . import ruleaudit, rulecompile, store
    if args.project:
        row = store.project_row(sb, str(args.project))
        if not row:
            print(f"找不到项目: {str(args.project)[:8]}")
            return 1
        projects = [row]
    else:
        projects = store.projects_with_rules(sb)
    reports = []
    for row in projects:
        pid = str(row.get("id") or "")
        owner = str(row.get("owner_id") or "")
        if not pid or not owner:
            continue
        try:
            hard, soft = store.shared_memories(sb, pid, owner, team_id=owner)
            rules = list(hard) + list(soft)
            compiled: dict = {}
            ids = [str(r.get("id")) for r in rules if r.get("id")]
            try:
                rows = store.rule_compiles_for(sb, ids) if ids else {}
                for r in rules:
                    item, sha = rulecompile.compile_input(r)
                    if item is None:
                        continue
                    got = rows.get((str(r.get("id")), sha))
                    if not isinstance(got, dict):
                        continue
                    res = got.get("result")
                    if isinstance(res, str):
                        try:
                            res = json.loads(res)
                        except ValueError:
                            res = None
                    if isinstance(res, dict):
                        compiled[str(r.get("id"))] = res
            except Exception:                           # noqa: BLE001 — 读不到编译结果只少那一类冲突
                compiled = {}
            rep = ruleaudit.public_report(ruleaudit.audit_rules(rules, compiled))
            rep["project_id8"] = pid[:8]
            reports.append(rep)
        except Exception as exc:                        # noqa: BLE001
            reports.append({"project_id8": pid[:8], "error": type(exc).__name__})
    # 池子只有团队层 + owner 本人的个人层(上面 shared_memories 按 owner 取), 写手各自的个人规则不在里面: 输出里写明口径,
    # 免得「无冲突」被读成写手那边也没问题(ROC1.0 审查; 按写手逐个汇总留到 1.0 之后)
    out = reports[0] if args.project else {"projects": reports}
    out["scope"] = ruleaudit.POOL_SCOPE
    out["scope_note"] = ruleaudit.POOL_SCOPE_NOTE
    if args.json:
        _print(out)
        return 0
    print(f"口径: {ruleaudit.POOL_SCOPE_NOTE}")
    for rep in reports:
        if rep.get("error"):
            print(f"{rep.get('project_id8')}: 读取失败({rep['error']})")
            continue
        print(f"{rep.get('project_id8')}: 生效规则 {rep['total']} 条(硬 {rep['hard']} / 软 {rep['soft']}), "
              f"重复簇 {len(rep['duplicate_clusters'])} 组(可归档 {len(rep['retire_candidates'])} 条), "
              f"冲突 {len(rep['conflicts'])} 处")
        if rep["retire_candidates"]:
            print("  可归档 memory_id: " + ", ".join(rep["retire_candidates"]))
        for c in rep["conflicts"]:
            ids = ", ".join(str(x) for x in c.get("rule_ids") or [])
            suffix = f" [{ids}]" if ids else ""
            print(f"  - {c.get('type')}: {c.get('description')}{suffix}")
    return 0


def _dispatch(ap: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.cmd == "selftest":
        return selftest()
    if args.cmd == "sync-skill":
        return _sync_skill(check=args.check)
    if args.cmd == "angle-prior":
        if not (args.project or args.backtest):
            ap.error("angle-prior: 给 --project 或 --backtest(或两个都给)")
        if args.backtest and args.cells and not args.project:
            return _angle_prior(args)             # 离线回测: 不连库、不 import config / db
    if args.cmd == "angle-sim":
        if not (args.project or args.profile):
            ap.error("angle-sim: 给 --project 或 --profile")
        if args.profile or _angle_sim_profile(args, live=False) is not None:
            return _angle_sim(args)               # 快照 / 给定 Profile: 不连库、不 import config / db

    if args.cmd == "knowledge-check":
        return _knowledge_check(args)             # 不连库

    # 以下要连库, 到这一步才 import(让 selftest 不需要任何第三方依赖)
    import config
    import db as db_mod
    from . import core

    # CLI 进程跑完就退出: open 之类的命令触发的后台补编(D-121)会被杀在半路 —— Jev 那边照样编完、照样花钱, 结果却没人
    # 存。CLI 里要编就用 compile-rules(同步跑完)。
    config.RULE_COMPILE_AUTO = False

    if args.cmd == "health":
        import dedup
        from . import vocab
        v_ok, v_note = vocab.vendor_checksum_ok()
        _print({"embeddings": dedup.embeddings_available(),
                "vendored_vocab": {"ok": v_ok, "note": v_note}})
        return 0

    sb = core.sb()
    if args.cmd == "doctor":
        return _doctor(core, sb, args.project)
    if args.cmd == "ingest":
        return _ingest(core, sb, args)
    if args.cmd == "tv-map":
        return _tv_map(core, sb, args)
    if args.cmd == "tv-sync":
        return _tv_sync_logged(core, sb, args)
    if args.cmd == "tv-resolve":
        return _tv_resolve(core, sb, args)
    if args.cmd == "delivery-format":
        return _delivery_format(core, sb, args)
    if args.cmd == "project-archive":
        return _project_archive(core, sb, args)
    if args.cmd == "export-target":
        from . import feishuexport
        return feishuexport.cli(sb, args)
    if args.cmd == "export-audit":
        from . import feishuexport
        return feishuexport.export_audit_cli(sb)
    if args.cmd == "rule-audit":
        return _rule_audit(core, sb, args)
    if args.cmd == "desk-readiness":
        from . import feishuexport
        return feishuexport.desk_readiness_cli(sb, days=args.days, as_json=args.json)
    if args.cmd == "flywheel-outcomes":
        from . import flywheel_outcomes
        out = flywheel_outcomes.flywheel_outcomes(sb, days=args.days, lag_days=args.lag_days)
        _print(out) if args.json else print(flywheel_outcomes.format_flywheel_outcomes(out))
        return 0
    if args.cmd == "compile-rules":
        return _compile_rules(core, sb, args)
    if args.cmd == "angle-prior":
        return _angle_prior(args)
    if args.cmd == "angle-sim":
        return _angle_sim(args, live=True)
    if args.cmd == "draw-report":
        return _draw_report(sb, args)
    if args.cmd == "lesson-exposure":
        return _lesson_exposure(sb, args)
    if args.cmd == "context-submit":
        return _context_submit(core, sb, args)
    if args.cmd == "context-show":
        return _context_show(core, sb, args)
    if args.cmd == "context-list":
        return _context_list(core, sb, args)
    if args.cmd == "context-retire":
        return _context_retire(core, sb, args)
    if args.cmd == "knowledge-import":
        return _knowledge_import(core, sb, args)
    if args.cmd == "knowledge-export":
        return _knowledge_export(core, sb, args)
    if args.cmd == "knowledge-list":
        return _knowledge_list(core, sb, args)
    if args.cmd == "knowledge-subscribe":
        return _knowledge_subscribe(core, sb, args)
    if args.cmd == "knowledge-retire":
        return _knowledge_retire(core, sb, args)
    if args.cmd == "projects":
        _print(core.list_projects(sb, user_id=args.user, team_id=args.team or args.user,
                                  include_archived=args.include_archived))
    elif args.cmd == "open":
        _print(core.build_writing_brief(
            sb, args.project, user_id=args.user, team_id=args.team or args.user,
            brief={"tactic": args.tactic, "draft_topic": args.topic}))
    elif args.cmd == "draw":
        out = core.draw_angles(sb, args.project, args.n,
                               avoid_days=args.avoid_days,
                               user_id=args.user, team_id=args.team or args.user, seed=args.seed)
        print(out["prompt_block"]) if args.block else _print(out)
    elif args.cmd == "backfill":
        def _prog(done, total):
            # 审计 ROB-011 之后回填是【流式】的 —— 分母是"目前为止发现的待回填
            # 条数", 会随着翻页往上走, 不是一开始就算好的总数。写清楚免得看的人
            # 以为进度条卡住或倒退。
            print(f"  已回填 {done} 条 / 已发现 {total} 条待回填", flush=True)
        out = core.backfill_fingerprints(
            sb, args.project, with_embeddings=not args.no_embeddings, progress=_prog)
        _print(out)
        if out["written"] == 0 and out["already"] == 0:
            print("\n⚠️ 这个项目没有任何历史成稿 —— 如果不是全新项目, "
                  "检查 project_id 是不是传错了。")
    elif args.cmd == "reembed":
        def _prog2(done, total):
            print(f"  {done}/{total}", flush=True)
        _print(core.reembed_fingerprints(sb, args.project, progress=_prog2))
    elif args.cmd == "recompute-fingerprints":
        def _prog3(done, total):
            print(f"  已重算 {done} 行 / 已扫描 {total} 行", flush=True)
        out = core.recompute_fingerprints(sb, args.project, progress=_prog3)
        _print(out)
        if out.get("ngram_unrecoverable"):
            print("\n⚠️ " + out["warning"])
    elif args.cmd == "reembed-rules":
        # ⚠️ 三件事都必须显式做, 少一件这个命令就会"看起来跑完了"而其实没干活:
        #
        # 1) **状态码不许吞。** db.backfill_memory_embeddings 特意把
        #    "没需要补的"(noop) 和 "没配 GOOGLE_API_KEY"(no_embedding_sdk) /
        #    "pgvector 列没建"(schema_missing) 分开返回 —— 它的 docstring 写着
        #    这几种以前一律塌成 int 0, 点了按钮显示"没有需要补算的记忆", 运维
        #    无从判断为什么没反应。这里按状态分别退出码, 别再塌回去。
        # 2) **要翻页。** 那个函数一轮最多 max_rows 条, 一次调用补不完。
        # 3) **要有停滞检测。** 它对算不出向量的行是 `continue` 跳过的 ——
        #    于是可能 status='ok' 但 updated=0, 而缺向量的行一条没少。
        #    "补不完就一直转"在这里会变成【死循环】: 每轮都查到同一批行、
        #    每轮都补 0 条。所以 updated==0 就停下并如实报, 不假装成功。
        total = 0
        for rnd in range(1, args.max_rounds + 1):
            out = db_mod.backfill_memory_embeddings(
                sb, args.user, max_rows=args.batch)
            st = (out or {}).get("status")
            if st == "noop":
                _print({"status": "done", "updated": total, "rounds": rnd - 1})
                if total == 0:
                    print("\n这个人名下没有缺向量的规则 —— 要么已经补齐, "
                          "要么他名下压根没有规则。")
                return 0
            if st != "ok":
                _print(out)
                print(f"\n⚠️ 补到第 {rnd} 轮停了, 已补 {total} 条。"
                      "上面的 status 是原因, **不是「补完了」**。")
                return 1
            n = int(out.get("updated") or 0)
            if n == 0:
                _print({"status": "stalled", "updated": total, "rounds": rnd})
                print("\n⚠️ 这一轮查到了缺向量的行, 却一条都没补上"
                      "(embed 返回空 / 写回被拒)。**停在这里, 不再空转** —— "
                      "服务端日志里有每行失败的原因(telemetry: "
                      "backfill_memory_row_failed)。")
                return 1
            total += n
            print(f"  第 {rnd} 轮: +{n} 条(累计 {total})", flush=True)
        _print({"status": "max_rounds_reached", "updated": total,
                "rounds": args.max_rounds})
        print(f"\n⚠️ 转满 {args.max_rounds} 轮还没补完, 已补 {total} 条。"
              "**没补完**, 再跑一次接着补(这个命令是幂等的)。")
        return 1
    elif args.cmd == "check":
        with open(args.file, encoding="utf-8") as fh:
            drafts = json.load(fh)
        _print(core.check_drafts(sb, args.project, drafts, user_id=args.user, team_id=args.team or args.user))
    return 0


if __name__ == "__main__":
    sys.exit(main())
