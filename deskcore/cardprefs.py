"""D-221. A writer's changes are applied to a copy, never to the project cache."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass

from logger_utils import mask_secrets
from . import context

log = logging.getLogger(__name__)
MAX_ADDED = 5
MAX_TEXT = 60
OPS = ("card_change", "card_off", "card_on", "card_reset", "card_add", "card_delete")
PREFIX = "context-v1:"


def _digest(obj):
    data = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Line:
    label: str
    path: tuple
    text: str
    cap: int
    locked: bool = False
    choices: tuple = ()


def lines(card):
    """Identify lines by meaning and source, independent of display order."""
    result = {}

    def add(label, obj, path, cap, field=None, prefix="", locked=False, choices=()):
        text = obj.get(field) if field else obj
        if not text:
            return
        identity = obj
        if path[0] == "facts":
            identity = {k: obj.get(k) for k in ("quote", "text", "sayable")}
        if path[0] == "directions":
            refs = obj.get("fact_ids", [])
            identity = [obj, [f for f in card.get("facts") or [] if f["id"] in refs]]
        key = _digest([label, identity])
        # Keep identical repeated lines individually addressable.
        while key in result:
            key = _digest(key)
        result[key] = Line(prefix or label, path + ((field,) if field else ()), text, cap, locked, choices)

    for key, title in (("background", "背景"), ("direction", "策略方向"), ("distinct", "项目特点")):
        add(title, card.get(key), (key,), context.TEXT_CAPS[key])
    aud, tone = card.get("audience") or {}, card.get("tone") or {}
    for i, label in enumerate(aud.get("labels") or []):
        add("人群标签", label, ("audience", "labels", i), 0, choices=tuple((a, a) for a in context.AUDIENCES))
    add("口吻", tone.get("stance"), ("tone", "stance"), 0, choices=tuple(context.STANCES.items()))
    add("人群", aud.get("who"), ("audience", "who"), context.WHO_MAX)
    add("语气", tone.get("voice"), ("tone", "voice"), context.VOICE_MAX)
    for group, field, label, cap in (("audience", "triggers", "在意", context.TRIGGER_MAX),
                                     ("tone", "use", "多用", context.USE_ITEM_MAX)):
        for i, text in enumerate((card.get(group) or {}).get(field) or []):
            add(label, text, (group, field, i), cap)
    for i, row in enumerate(tone.get("avoid") or []):
        add("别用", row, ("tone", "avoid", i), context.AVOID_TEXT_MAX, "text", "别用（" + row["why"] + "）")
    for i, row in enumerate(card.get("facts") or []):
        add("事实", row, ("facts", i), context.FACT_TEXT_MAX, "text",
            "事实（小心说）" if row["sayable"] == "careful" else "事实")
    for i, row in enumerate(card.get("red_lines") or []):
        add("红线", row, ("red_lines", i), context.INSTEAD_MAX, "instead",
            "红线 · " + row["rule"] + " → 换成", True)
    for i, row in enumerate(card.get("directions") or []):
        add("内容方向", row, ("directions", i), context.DIRECTION_ANGLE_MAX, "angle", row["name"])
    for i, text in enumerate(card.get("gaps") or []):
        add("资料没写的", text, ("gaps", i), context.GAP_MAX)
    return result


def _target(card, path):
    for key in path[:-1]:
        card = card[key]
    return card, path[-1]


def apply(card, prefs):
    """Validate edits against the original evidence before hiding any facts."""
    own = copy.deepcopy(card)
    available = lines(card)
    hidden, stale, extras = [], {}, []
    for key, edit in prefs.items():
        value = edit.get("text", "")
        if not isinstance(value, str) or value != mask_secrets(value):
            stale[key] = edit
            continue
        if key.startswith("add-"):
            if (len(extras) < MAX_ADDED and 0 < len(value) <= MAX_TEXT
                    and not context.validate(dict(card, distinct=value))):
                extras.append((key, value))
            else:
                stale[key] = edit
            continue
        line = available.get(key)
        if not line or (line.locked and edit.get("off")):
            stale[key] = edit
            continue
        if value:
            target, field = _target(own, line.path)
            target[field] = value
            if context.validate(own):
                target[field] = line.text
                stale[key] = edit
                continue
        if edit.get("off"):
            hidden.append(line.path)
    # Pop list entries backwards. Do not leave dangling fact references.
    for path in sorted(hidden, reverse=True):
        if path[0] in ("facts", "directions") or path[:2] == ("tone", "avoid"):
            path = path[:-1]
        target, field = _target(own, path)
        target.pop(field)
    if hidden:
        ids = {f["id"] for f in own.get("facts") or []}
        for row in own.get("directions") or []:
            row["fact_ids"] = [fid for fid in row.get("fact_ids") or [] if fid in ids]
    return own, extras, stale


def _identity(pid, uid):
    return {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"deskcore:card:{pid}:{uid}")),
            "user_id": str(uid), "project_id": str(pid), "scope": "project",
            "layer": "personal", "memory_type": "note"}


def _scoped(query, identity):
    for key, value in identity.items():
        query = query.eq(key, value)
    return query


def _load(client, identity):
    rows = _scoped(client.table("memories").select("content,source_feedback"), identity).limit(1).execute().data
    if not rows:
        return {}, ""
    rev = rows[0]["source_feedback"]
    if not rev.startswith(PREFIX):
        raise ValueError("unexpected note")
    return json.loads(rows[0]["content"]), rev


def personal(client, pid, uid, state):
    if not uid or not state or state.get("status") != "ready":
        return state
    try:
        prefs, _ = _load(client, _identity(pid, uid))
        if prefs:
            card, extras, _ = apply(state["card"], prefs)
            return dict(state, card=card, additions=[s for _, s in extras], personalized=True)
    except Exception as exc:
        log.warning("personal card unavailable (%s)", type(exc).__name__)
    return state


def render(state, level):
    card = state["card"]
    if not state.get("personalized"):
        return context.render(card, level, version=state["v"], built_at=state.get("ready_at"))
    # Only called after the source and every edit passed the shared card validator.
    # The vendored validator must not be changed. Hidden quotes are still evidence.
    header = context.HEADER[level].format(v=state["v"], d=context._mmdd(state.get("ready_at")))
    sections = context._sections(card, level)
    if state["additions"]:
        sections.append(context._Section("mine", "【我的补充】", state["additions"], 0, -1, False))
    chosen = {s.key: min(s.must, len(s.items)) for s in sections}
    # Hiding a short fact can move a longer sixth fact into the compact top five.
    # Keep the longest prefix that fits with every red line. Full/show stay intact.
    if level == context.COMPACT:
        while chosen["facts"] and len(context._text(header, sections, chosen)) > context.CAPS[level]:
            chosen["facts"] -= 1
    for section in sorted(sections, key=lambda s: s.prio):
        for n in range(chosen[section.key] + 1, len(section.items) + 1):
            trial = dict(chosen, **{section.key: n})
            if len(context._text(header, sections, trial)) > context.CAPS[level]:
                break
            chosen = trial
    text = context._text(header, sections, chosen)
    return text if len(text) <= context.CAPS[level] else None


def _stamp(state, rev):
    return _digest([state["v"], state["card"], rev])


def page(client, pid, uid, state):
    prefs, rev = _load(client, _identity(pid, uid))
    _, extras, stale = apply(state["card"], prefs)
    rows = []
    for key, line in lines(state["card"]).items():
        edit = prefs.get(key, {}) if key not in stale else {}
        rows.append(dict(key=key, label=line.label, text=edit.get("text") or line.text,
                         cap=line.cap, locked=line.locked, off=bool(edit.get("off")), changed=bool(edit),
                         choices=line.choices))
    return dict(stamp=_stamp(state, rev), version=state["v"], rows=rows, extras=extras,
                remaining=MAX_ADDED - sum(k.startswith("add-") for k in prefs), max_text=MAX_TEXT,
                stale=[(k, e["original"], e.get("text")) for k, e in stale.items()])


def edit(client, pid, editor, name, state, op, form):
    if not state or state.get("status") != "ready":
        return "card_stale"
    identity = _identity(pid, editor.user_id)
    prefs, rev = _load(client, identity)
    if form.get("stamp") != _stamp(state, rev):
        return "card_stale"
    previous = json.dumps(prefs, ensure_ascii=False)
    key = form.get("line", "")
    text = (form.get("text") or "").strip()
    line = lines(state["card"]).get(key)
    if op in ("card_change", "card_add") and (not text or mask_secrets(text) != text):
        return "card_invalid"
    if op == "card_add":
        if len(text) > MAX_TEXT or sum(k.startswith("add-") for k in prefs) >= MAX_ADDED:
            return "card_invalid"
        key = "add-" + uuid.uuid4().hex
        prefs[key] = {"original": "个人补充", "text": text}
    elif op == "card_delete" and key.startswith("add-") and key in prefs:
        del prefs[key]
    elif op == "card_reset" and key in prefs:
        del prefs[key]
    elif line and op in ("card_change", "card_off", "card_on"):
        if line.locked and op != "card_change":
            return "card_invalid"
        item = prefs.setdefault(key, {"original": line.text})
        if op == "card_change":
            item["text"] = text
        else:
            item["off"] = op == "card_off"
        if not item.get("off") and item.get("text", line.text) == line.text:
            del prefs[key]
    else:
        return "card_invalid"
    # A change cannot silently invalidate another edit (e.g. a duplicate audience label).
    prior_stale = apply(state["card"], json.loads(previous))[2]
    stale = apply(state["card"], prefs)[2]
    if key in stale or stale.keys() - prior_stale.keys():
        return "card_invalid"
    new_rev = PREFIX + uuid.uuid4().hex
    values = {"content": json.dumps(prefs, ensure_ascii=False), "source_feedback": new_rev}
    table = client.table("memories")
    if rev:
        saved = _scoped(table.update(values), identity).eq("source_feedback", rev).execute()
    else:
        try:
            saved = table.insert({**identity, **values, "status": "candidate"}).execute()
        except Exception as exc:
            if str(getattr(exc, "code", "")) == "23505":
                return "card_stale"
            raise
    if not saved.data:
        return "card_stale"
    # Use only opaque revisions in the shared edit log. No private text or quotes.
    try:
        client.table("rule_edits").insert({
            "project_id": pid, "memory_id": identity["id"], "target": "rule",
            "action": "text" if rev else "create", "via": "page", "by_name": name, "by_key": editor.key_fp,
            "before": {"revision": rev} if rev else None,
            "after": {"revision": new_rev, "card_op": op, "version": state["v"]},
        }).execute()
    except Exception as exc:
        log.error("personal card audit failed (%s)", type(exc).__name__)
        # No cross-table transaction in PostgREST. Restore only our own revision,
        # and never overwrite a subsequent edit from a different tab.
        try:
            prior = {"content": previous, "source_feedback": PREFIX + uuid.uuid4().hex}
            rollback = _scoped(client.table("memories").update(prior), identity)
            if rollback.eq("source_feedback", new_rev).execute().data:
                return "busy"
        except Exception as rollback_error:
            log.error("personal card rollback unconfirmed (%s)", type(rollback_error).__name__)
        return "card_audit"
    return "card_saved"
