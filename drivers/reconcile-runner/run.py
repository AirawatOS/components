"""reconcile-runner (gap G-16, L4 / UNI-036): reconcile items from an organisation's systems, by configuration.

Generic: what is reconciled, from which systems, with which checks, and who reviews come from the organisation's
records — `reconcile.job` (the work and its sources) and `reconcile.ruleset` (the checks) — never from this code.

Each run, for every active job:
  1. LIST the work through a catalogue operation (keyed per hour, so a repeat run within the hour asks once).
  2. GATHER each item's documents through catalogue operations, each with a key fixed per item and part, so the
     same question is never asked twice and a run can stop anywhere and resume.
  3. MATCH with the ruleset (the MATCH section below: deterministic, no AI).
  4. EXPLAIN an exception with the model — advisory only, it cannot change the result; if the model is unavailable
     the case says so and still goes ahead.
  5. ROUTE the exception to the reviewer role as a Task Inbox decision with the job's choices.
  6. When decided (or matched), WRITE BACK the outcome through the job's write operation, then close.

One `reconcile.match` record per item carries the state, the sources used (operation request ids), the findings,
the AI note, the decision and the write-back, versioned on every change.
"""
import hashlib, json, re, sys, os

import aos                                        # noqa: E402
from aos import ctx                               # noqa: E402

# ==== MATCH — generic match-reconcile (gap G-16): pure, deterministic, no I/O, no clock, no model ====
# Generic match-reconcile (gap G-16): compare one item's documents from two or three sources by a RULESET.
#
# Pure: no I/O, no clock, no model. The same ruleset and documents always give the same result, so a result can be
# re-checked later and the AI note (made elsewhere) can never change it.
#
# documents = {
#   "<source>": {"header": {...}, "lines": [{...}, ...]},   # any number of sources; a missing source = None
# }
# ruleset = {
#   "name": "invoice-3-way", "version": "0.1.0",
#   "primary": "invoice",                                   # the source whose lines are checked
#   "join":    {"invoice": "purchase_order_line_id", "order": "line_id", "receipt": "line_id"},
#   "sum":     {"receipt": ["received_quantity"]},          # several lines with one key → these fields are added up
#   "header_checks": [ {id, kind, severity, ...}, ... ],
#   "line_checks":   [ {id, kind, severity, ...}, ... ],
# }
# Check kinds
#   header: present {source} · field_in {source, field, values} · field_not_in {…} · sum_equals {source, field,
#           lines_field, abs_tol} · not_seen {key: [fields]} (duplicate: the caller passes the keys already matched)
#   line:   present {source} · compare {left: "src.field", op: "<=" | ">=" | "==", right: "src.field",
#           tolerance?: {pct, abs}} · product_equals {field, of: [a, b], abs_tol}
# severity: "exception" | "note". A check whose inputs are missing is SKIPPED (another check reports the absence).
# Result: {"status": matched | matched_with_notes | exception, "exceptions", "notes", "header": [...], "lines": [...],
#          "ruleset": "name@version"} — only checks that did not pass are listed, each with its numbers.
from decimal import Decimal, InvalidOperation

SEVERITIES = ("exception", "note")


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


def _out(v):
    """Decimal → a plain JSON number (int when whole)."""
    if v is None:
        return None
    return int(v) if v == v.to_integral_value() else float(v)


def _ref(path, ctx):
    """'source.field' → the value in this line's context (each source's matched line)."""
    src, _, field = str(path).partition(".")
    row = ctx.get(src)
    return None if row is None else row.get(field)


def _tol(base, tol):
    if not tol or base is None:
        return Decimal(0)
    pct = _num(tol.get("pct")) or Decimal(0)
    ab = _num(tol.get("abs")) or Decimal(0)
    return max(abs(base) * pct / Decimal(100), ab)


def _index(lines, key, add):
    """Lines by join key; lines sharing a key are merged, with the `add` fields summed."""
    out = {}
    for ln in lines or []:
        k = ln.get(key)
        if k is None:
            continue
        if k not in out:
            out[k] = dict(ln)
            continue
        for f in add or []:
            a, b = _num(out[k].get(f)), _num(ln.get(f))
            if a is not None and b is not None:
                out[k][f] = _out(a + b)
    return out


def _check_header(c, docs, seen):
    kind, src = c.get("kind"), c.get("source")
    doc = docs.get(src) if src else None
    hdr = (doc or {}).get("header") or {}
    if kind == "present":
        return None if doc else {"detail": f"no {src} found"}
    if kind in ("field_in", "field_not_in"):
        if not doc:
            return "skip"
        v = hdr.get(c["field"])
        bad = (v not in c["values"]) if kind == "field_in" else (v in c["values"])
        return {"detail": f"{src} {c['field']} is {v!r}", "value": v} if bad else None
    if kind == "sum_equals":
        if not doc:
            return "skip"
        total = _num(hdr.get(c["field"]))
        parts = [_num(ln.get(c["lines_field"])) for ln in doc.get("lines") or []]
        if total is None or any(p is None for p in parts):
            return "skip"
        s = sum(parts, Decimal(0))
        if abs(total - s) > (_num(c.get("abs_tol")) or Decimal(0)):
            return {"detail": f"{src} {c['field']} {_out(total)} ≠ sum of lines {_out(s)}",
                    "total": _out(total), "sum_of_lines": _out(s), "difference": _out(total - s)}
        return None
    if kind == "not_seen":
        src0 = c.get("source")
        h = ((docs.get(src0) or {}).get("header")) or {}
        key = tuple(h.get(f) for f in c["key"])
        if any(k is None for k in key):
            return "skip"
        return {"detail": "already seen: " + " / ".join(map(str, key))} if key in (seen or set()) else None
    raise ValueError(f"unknown header check kind {kind!r} ({c.get('id')})")


def _check_line(c, ctx):
    kind = c.get("kind")
    if kind == "present":
        return None if ctx.get(c["source"]) is not None else {"detail": f"no {c['source']} line"}
    if kind == "compare":
        left, right = _num(_ref(c["left"], ctx)), _num(_ref(c["right"], ctx))
        if left is None or right is None:
            return "skip"
        t = _tol(right, c.get("tolerance"))
        op = c["op"]
        ok = (left <= right + t) if op == "<=" else (left >= right - t) if op == ">=" else (abs(left - right) <= t)
        if ok:
            return None
        return {"detail": f"{c['left']} {_out(left)} vs {c['right']} {_out(right)}", "left": _out(left),
                "right": _out(right), "difference": _out(left - right),
                "difference_pct": _out(((left - right) / right * 100).quantize(Decimal("0.01"))) if right else None,
                "tolerance": _out(t)}
    if kind == "product_equals":
        v = _num(_ref(c["field"], ctx))
        a, b = (_num(_ref(x, ctx)) for x in c["of"])
        if v is None or a is None or b is None:
            return "skip"
        p = a * b
        if abs(v - p) > (_num(c.get("abs_tol")) or Decimal(0)):
            return {"detail": f"{c['field']} {_out(v)} ≠ {_out(a)} × {_out(b)} = {_out(p)}",
                    "value": _out(v), "expected": _out(p), "difference": _out(v - p)}
        return None
    raise ValueError(f"unknown line check kind {kind!r} ({c.get('id')})")


def _finding(c, r):
    sev = c.get("severity", "exception")
    if sev not in SEVERITIES:
        raise ValueError(f"severity must be exception or note ({c.get('id')})")
    return dict({"check": c["id"], "severity": sev}, **r)


def reconcile(documents, ruleset, seen=None):
    docs = documents or {}
    prim = ruleset["primary"]
    join = ruleset.get("join") or {}
    adds = ruleset.get("sum") or {}
    header = []
    for c in ruleset.get("header_checks") or []:
        r = _check_header(c, docs, seen)
        if r not in (None, "skip"):
            header.append(_finding(c, r))
    lines = []
    if docs.get(prim):
        idx = {s: _index((docs.get(s) or {}).get("lines"), join[s], adds.get(s))
               for s in join if s != prim and docs.get(s) is not None}
        for ln in docs[prim].get("lines") or []:
            k = ln.get(join[prim])
            ctx = {prim: ln}
            for s in join:
                if s != prim:
                    ctx[s] = (idx.get(s) or {}).get(k)
            found = []
            for c in ruleset.get("line_checks") or []:
                r = _check_line(c, ctx)
                if r not in (None, "skip"):
                    found.append(_finding(c, r))
            lines.append({"key": k, "line": ln.get("line_id"), "description": ln.get("description"),
                          "findings": found})
    allf = header + [f for ln in lines for f in ln["findings"]]
    exc = sum(1 for f in allf if f["severity"] == "exception")
    notes = sum(1 for f in allf if f["severity"] == "note")
    return {"status": "exception" if exc else ("matched_with_notes" if notes else "matched"),
            "exceptions": exc, "notes": notes, "header": header, "lines": lines,
            "ruleset": f"{ruleset.get('name')}@{ruleset.get('version')}"}


# The ruleset the owner approved for supplier invoices (2026-12-08). Organisations keep their own copy as a
# reconcile.ruleset record; this is the default the runner falls back to only in tests.
INVOICE_3_WAY = {
    "name": "invoice-3-way", "version": "0.1.0", "primary": "invoice",
    "join": {"invoice": "purchase_order_line_id", "order": "line_id", "receipt": "line_id"},
    "sum": {"receipt": ["received_quantity"]},
    "header_checks": [
        {"id": "order_exists", "kind": "present", "source": "order", "severity": "exception"},
        {"id": "order_not_cancelled", "kind": "field_not_in", "source": "order", "field": "status",
         "values": ["cancelled"], "severity": "exception"},
        {"id": "supplier_active", "kind": "field_in", "source": "supplier", "field": "status",
         "values": ["active"], "severity": "exception"},
        {"id": "total_equals_lines", "kind": "sum_equals", "source": "invoice", "field": "total",
         "lines_field": "amount", "abs_tol": 0.01, "severity": "exception"},
        {"id": "not_duplicate", "kind": "not_seen", "source": "invoice", "key": ["supplier_id", "supplier_reference"],
         "severity": "exception"},
    ],
    "line_checks": [
        {"id": "order_line_exists", "kind": "present", "source": "order", "severity": "exception"},
        {"id": "goods_received", "kind": "present", "source": "receipt", "severity": "exception"},
        {"id": "quantity_over_received", "kind": "compare", "left": "invoice.quantity", "op": "<=",
         "right": "receipt.received_quantity", "severity": "exception"},
        {"id": "quantity_under_received", "kind": "compare", "left": "invoice.quantity", "op": ">=",
         "right": "receipt.received_quantity", "severity": "note"},
        {"id": "price_above_order", "kind": "compare", "left": "invoice.unit_price", "op": "<=",
         "right": "order.unit_price", "tolerance": {"pct": 1, "abs": 5}, "severity": "exception"},
        {"id": "price_below_order", "kind": "compare", "left": "invoice.unit_price", "op": ">=",
         "right": "order.unit_price", "severity": "note"},
        {"id": "line_amount", "kind": "product_equals", "field": "invoice.amount",
         "of": ["invoice.quantity", "invoice.unit_price"], "abs_tol": 0.01, "severity": "exception"},
    ],
}
# ==== MATCH END ====


OPEN = ("gathering", "awaiting_review", "decided", "writing_back")
def int_setting(name, default):
    """A whole-number setting. Studio's Test and an install pass every declared setting, so one left blank arrives as
    "" — that means "use the default", not an error. A value that is not a whole number stops the run with its name."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        raise SystemExit(f"FAIL: setting {name} must be a whole number, got {raw!r}")
    if val < 1:
        raise SystemExit(f"FAIL: setting {name} must be 1 or more, got {val}")
    return val


NEW_PER_RUN = int_setting("RECONCILE_NEW_PER_RUN", 10)   # new items started per job per run (gentle on systems)
AI_SYSTEM = ("You explain reconciliation findings to a finance officer. Use only the numbers given. In at most three "
             "short sentences say what differs, the most likely cause, and what to check before deciding. Do not "
             "decide, do not invent figures, no greeting.")


def _producer():
    c = ctx.component
    cid, ver = getattr(c, "id", "") or "ds:airawatdeveloper:driver/reconcile-runner", getattr(c, "version", "")
    return f"{cid}@{ver}" if ver else cid


def _slug(s, n=60):
    s = re.sub(r"[^a-z0-9]+", "-", str(s or "").lower()).strip("-")
    return (s[:n] + "-" + hashlib.sha256(str(s).encode()).hexdigest()[:8]) if len(s) > n else (s or "x")


def _resolve(v, env):
    """'$item.invoice_id' / '$decision.rationale' / '$match.summary' → the value; dicts and lists recursively."""
    if isinstance(v, str) and v.startswith("$") and "." in v:
        root, _, path = v[1:].partition(".")
        cur = env.get(root)
        for p in path.split("."):
            cur = cur.get(p) if isinstance(cur, dict) else None
        return cur
    if isinstance(v, dict):
        return {k: _resolve(x, env) for k, x in v.items()}
    if isinstance(v, list):
        return [_resolve(x, env) for x in v]
    return v


def _ask(spec, env, key, retry=False):
    """File (or find) one catalogue operation for this spec. Returns the Operation handle."""
    return ctx.operation(spec["operation"], params=_resolve(spec.get("params") or {}, env),
                         body=_resolve(spec.get("body") or {}, env) or None, key=key, retry_failed=retry)


def _match_id(job, item_id):
    return f"ds:{ctx.tenant}:reconcile/match/{_slug(job['name'], 30)}-{_slug(item_id)}"


# ---- 1. list -------------------------------------------------------------------------------------------------
def list_items(job):
    spec = job["list"]
    hour = aos.now()[:13]
    op = _ask(spec, {}, key=f"{job['name']}:list:{hour}")
    if op.status != "done":
        return []                                     # answered by a later run; open items still progress
    res = op.result or {}
    return res.get("items") if isinstance(res, dict) and "items" in res else (res if isinstance(res, list) else [])


# ---- 2 + 3. gather and match -----------------------------------------------------------------------------------
def gather(job, m):
    """Ask for every source part; return (docs, refs, problem). docs is None while anything is still pending."""
    env = {"item": m["item"]}
    docs, refs, pending, problem = {}, {}, False, None
    for src, parts in job["sources"].items():
        got, absent = {}, True
        for part in ("header", "lines"):
            spec = parts.get(part)
            if not spec:
                continue
            retry = (m.get("retries") or {}).get(f"{src}:{part}", 0) < int(job.get("retries", 2))
            op = _ask(spec, env, key=f"{job['name']}:{m['item_id']}:{src}:{part}")
            refs[f"{src}.{part}"] = op.id
            if op.status in ("pending", "sent", "waiting"):
                pending = True
            elif op.status == "done":
                r = op.result
                if part == "lines":
                    if isinstance(r, dict) and r.get("truncated"):
                        problem = f"{src} has more lines than one answer holds ({r.get('total')})"
                    got["lines"] = (r or {}).get("items", []) if isinstance(r, dict) else list(r or [])
                else:
                    got["header"] = r or {}
                absent = False
            elif op.status == "rejected" and op.outcome == "not_found":
                pass                                      # the system has no such record → the checks report it
            elif op.status == "failed" and retry:
                ctx.operation(spec["operation"], params=_resolve(spec.get("params") or {}, env),
                              body=_resolve(spec.get("body") or {}, env) or None,
                              key=f"{job['name']}:{m['item_id']}:{src}:{part}", retry_failed=True)
                m.setdefault("retries", {})[f"{src}:{part}"] = (m.get("retries") or {}).get(f"{src}:{part}", 0) + 1
                pending = True
            else:
                problem = f"{spec['operation']} {op.status}" + (f" ({op.outcome})" if op.outcome else "") + \
                          (f": {op.reason}" if op.reason else "")
        docs[src] = None if absent else {"header": got.get("header") or {}, "lines": got.get("lines") or []}
    if problem:
        return None, refs, problem
    return (None if pending else docs), refs, None


def _seen_keys(job, rs, this_id):
    """Header keys of this job's other items already matched — for a ruleset's not_seen (duplicate) check."""
    keys = set()
    chk = next((c for c in rs.get("header_checks") or [] if c.get("kind") == "not_seen"), None)
    if not chk:
        return keys
    for st in ("closed", "decided", "writing_back", "awaiting_review"):
        for o in ctx.query("reconcile.match", {"job": job["name"], "status": st}):
            if o["id"] != this_id and o.get("key_fields"):
                keys.add(tuple(o["key_fields"].get(f) for f in chk["key"]))
    return keys


def _key_fields(rs, docs):
    chk = next((c for c in rs.get("header_checks") or [] if c.get("kind") == "not_seen"), None)
    if not chk:
        return None
    h = ((docs.get(chk["source"]) or {}).get("header")) or {}
    return {f: h.get(f) for f in chk["key"]}


# ---- 4. explain ------------------------------------------------------------------------------------------------
def explain(job, m, result):
    facts = {"item": m["item_id"], "header_findings": result["header"],
             "line_findings": [ln for ln in result["lines"] if ln["findings"]]}
    try:
        r = ctx.complete([{"role": "system", "content": AI_SYSTEM},
                          {"role": "user", "content": json.dumps(facts, ensure_ascii=False)}], max_tokens=220)
        text = (r.get("content") or "").strip()
        model = r.get("model")
    except Exception as e:                                # the AI is advisory: its absence never blocks the case
        text, model = "", None
        print(f"[reconcile] AI note unavailable for {m['item_id']}: {str(e)[:120]}", flush=True)
    if not text:
        return None                                       # no note is better than a note that says nothing
    rid = f"ds:{ctx.tenant}:governance/recommendation/reconcile-{_slug(job['name'], 30)}-{_slug(m['item_id'])}-note"
    ctx.write({"schema": "governance.recommendation", "id": rid, "title": f"What differs on {m['item_id']}",
               "proposed_action": "review", "rationale": text, "evidence": [m["id"]], "method": "model",
               "narrative_model": model, "produced_by": _producer(), "created_at": aos.now()})
    return rid


# ---- 5. route --------------------------------------------------------------------------------------------------
def route(job, m, result, note_id, body=None):
    rv = job["review"]
    env = {"item": m["item"], "match": {"exceptions": result["exceptions"], "notes": result["notes"]}}
    title = _fmt(rv.get("title") or "Reconciliation exception: {item_id}", m, result)
    base = f"ds:{ctx.tenant}"
    sl = f"reconcile-{_slug(job['name'], 30)}-{_slug(m['item_id'])}"
    cid, tid = f"{base}:case/{sl}", f"{base}:task/{sl}"
    ctx.write({"schema": "platform.case", "id": cid, "title": title, "status": "open", "opened_at": aos.now(),
               "opened_by": _producer(), "subjects": [m["id"]]})
    opts = {}
    for ch in rv["choices"]:
        oid = f"{base}:governance/recommendation/{sl}-{_slug(ch['id'], 30)}"
        ctx.write({"schema": "governance.recommendation", "id": oid, "title": ch["title"], "proposed_action": ch["id"],
                   "rationale": ch.get("description", ""), "evidence": [x for x in (m["id"], note_id) if x],
                   "method": "rule", "case": cid, "for_task": tid, "produced_by": _producer(), "created_at": aos.now()})
        opts[oid] = ch["id"]
    actor = rv["role"] if str(rv["role"]).startswith("role://") else f"role://{ctx.tenant}/{rv['role']}"
    ctx.write({"schema": "platform.task", "id": tid, "case": cid, "title": title, "verb": "decide", "decision_kind": "select",
               "assignee": actor, "status": "open", "options": list(opts), "subjects": [x for x in (m["id"], note_id) if x],
               "note_required_for": [oid for oid, ch in opts.items()
                                     if any(c["id"] == ch and c.get("note_required") for c in rv["choices"])],
               "created_at": aos.now()})
    ctx.write({"schema": "platform.inbox_item", "id": f"{base}:platform/inbox_item/{sl}", "actor": actor,
               "title": title, "body": body or _summary(result), "ref": tid, "kind": "task", "status": "unread", "source": SOURCE,
               "created_at": aos.now()})
    return tid, opts, cid


def _fmt(t, m, result):
    vals = dict(m["item"], item_id=m["item_id"], exceptions=result["exceptions"], notes=result["notes"])
    try:
        return t.format(**vals)
    except (KeyError, IndexError, ValueError):
        return t


# ==== PLAIN WORDS (presentation only: what a reviewer reads; the match above is unchanged) ====
SOURCE = "Reconcile Runner"                               # shown in the Task Inbox as where the item came from


def _words(path):
    return str(path or "").replace(".", " ").replace("_", " ").strip()


def _n(v):
    try:
        f = float(v)
        return f"{f:,.2f}".rstrip("0").rstrip(".") if f != int(f) else f"{int(f):,}"
    except (TypeError, ValueError):
        return str(v)


def describe(f, c, ln=None):
    """One finding as a sentence. A check may carry its own `message` (a template over left, right, difference,
    difference_pct, tolerance, value, expected, line, source, field, detail); otherwise a plain default by kind."""
    where = str((ln or {}).get("description") or (ln or {}).get("line") or "")
    vals = {k: ("" if f.get(k) is None else _n(f.get(k))) for k in ("left", "right", "difference", "difference_pct",
                                                                   "tolerance", "value", "expected")}
    vals.update(line=where, source=_words(c.get("source")), field=_words(c.get("field")), detail=f.get("detail", ""))
    if c.get("message"):
        try:
            return str(c["message"]).format(**vals)
        except (KeyError, IndexError, ValueError):
            pass
    pre = f"{where}: " if where else ""
    k = c.get("kind")
    if k == "compare":
        s = f"{pre}{_words(c.get('left'))} {vals['left']} vs {_words(c.get('right'))} {vals['right']}"
        try:
            d = float(f.get("difference"))
            s += f" — {_n(abs(d))} {'more' if d > 0 else 'less'}"
            if f.get("difference_pct") not in (None, "", 0):
                s += f" ({_n(abs(float(f['difference_pct'])))}%)"
        except (TypeError, ValueError):
            pass
        return s
    if k == "present":
        return f"{pre}no {_words(c.get('source'))}{' line' if ln else ''} found"
    if k in ("field_in", "field_not_in"):
        return f"{pre}the {_words(c.get('source'))} {_words(c.get('field'))} is “{f.get('value')}”"
    if k == "product_equals":
        return f"{pre}{_words(c.get('field'))} is {vals['value']} but should be {vals['expected']}"
    if k == "sum_equals":
        return f"{pre}{_words(c.get('source'))} {_words(c.get('field'))} does not equal the sum of its lines ({f.get('detail', '')})"
    if k == "not_seen":
        return f"{pre}looks like a duplicate ({f.get('detail', '')})"
    return pre + _words(f.get("check")) + (f" — {f.get('detail')}" if f.get("detail") else "")


def _facts(item):
    """The listed item's own plain fields, for the first line of the summary (no ids already in the title)."""
    out = []
    for k, v in (item or {}).items():
        if isinstance(v, (str, int, float)) and not isinstance(v, bool) and v != "" and len(out) < 6:
            out.append(f"{_words(k).capitalize()} {_n(v) if not isinstance(v, str) else v}")
    return " · ".join(out)


def _summary(result, rs=None, item=None):
    """What the reviewer reads: the item's facts, then what needs review, then what is for information."""
    checks = {c["id"]: c for c in ((rs or {}).get("header_checks") or []) + ((rs or {}).get("line_checks") or [])}
    rows = [(f, None) for f in result["header"]] + [(f, ln) for ln in result["lines"] for f in ln["findings"]]
    exc = [describe(f, checks.get(f["check"], {"id": f["check"]}), ln) for f, ln in rows if f["severity"] == "exception"]
    nts = [describe(f, checks.get(f["check"], {"id": f["check"]}), ln) for f, ln in rows if f["severity"] != "exception"]
    out = [_facts(item)] if item else []
    if exc:
        out += ["Needs review:"] + [f"• {x}" for x in exc[:12]] + ([f"… and {len(exc) - 12} more"] if len(exc) > 12 else [])
    if nts:
        out += ["For information:"] + [f"• {x}" for x in nts[:6]] + ([f"… and {len(nts) - 6} more"] if len(nts) > 6 else [])
    return "\n".join(x for x in out if x)


def _refresh_inbox(job, rs, m):
    """An item already waiting for review gets today's wording (items written by an older version). Never blocks."""
    try:
        iid = f"ds:{ctx.tenant}:platform/inbox_item/reconcile-{_slug(job['name'], 30)}-{_slug(m['item_id'])}"
        cur = ctx.get(iid, "platform.inbox_item")
        body = _summary(m.get("result") or {"header": [], "lines": []}, rs, m.get("item"))
        if cur and (cur.get("body") != body or cur.get("source") != SOURCE):
            ctx.update(iid, "platform.inbox_item", body=body, source=SOURCE)
    except Exception as e:
        print(f"[reconcile] could not refresh the inbox item for {m.get('item_id')}: {str(e)[:120]}", flush=True)


# ---- 6. decision and write-back --------------------------------------------------------------------------------
def read_decision(m):
    task = ctx.get(m["task"], "platform.task") or {}          # read by id: name the record type (the grant's scope)
    if task.get("status") != "done" or not task.get("decision"):
        return None
    d = ctx.get(task["decision"], "governance.decision") or {}
    choice = (m.get("options") or {}).get(d.get("selected"))
    if not choice:
        return {"id": d.get("id"), "choice": None, "problem": "the decision did not select one of the choices"}
    if choice in (m.get("note_required") or []) and len(str(d.get("rationale") or "").strip()) < 3:
        return {"id": d.get("id"), "choice": None, "problem": f"'{choice}' needs a note and the decision has none"}
    return {"id": d.get("id"), "choice": choice, "by": d.get("authority"), "at": d.get("decided_at"),
            "rationale": d.get("rationale") or ""}


def write_back(job, m, choice, decision=None):
    wb = job.get("write_back")
    if not wb:
        return "closed", None
    body = (wb.get("choices") or {}).get(choice)
    if body is None:
        return "closed", None                             # this choice writes nothing back
    env = {"item": m["item"], "decision": decision or {}, "match": {"summary": m.get("summary", "")}}
    op = _ask({"operation": wb["operation"], "params": wb.get("params"), "body": body}, env,
              key=f"{job['name']}:{m['item_id']}:write-back:{choice}")
    if op.status == "done":
        return "closed", op.id
    if op.status in ("rejected", "failed"):
        return "write_back_refused", f"{op.id}: {op.outcome or op.status} {op.reason or ''}".strip()
    return "writing_back", op.id


# ---- the run ---------------------------------------------------------------------------------------------------
def step(job, rs, m):
    """Advance one item by as much as is ready now. Returns the changes to save on its record."""
    st = m["status"]
    if st == "gathering":
        docs, refs, problem = gather(job, m)
        ch = {"sources": refs, "retries": m.get("retries")}
        if problem:
            return dict(ch, status="blocked", reason=problem)
        if docs is None:
            return ch
        result = reconcile(docs, rs, seen=_seen_keys(job, rs, m["id"]))
        ch.update(result=result, matched_status=result["status"], exceptions=result["exceptions"], notes=result["notes"],
                  key_fields=_key_fields(rs, docs), summary=_summary(result, rs, m.get("item")), matched_at=aos.now())
        if result["status"] == "exception":
            note = explain(job, m, result)
            tid, opts, cid = route(job, m, result, note, ch["summary"])
            return dict(ch, status="awaiting_review", ai_note=note, task=tid, case=cid, options=opts,
                        note_required=[c["id"] for c in job["review"]["choices"] if c.get("note_required")])
        choice = "matched"
        nst, ref = write_back(job, dict(m, summary=ch["summary"]), choice)
        return dict(ch, status=nst, choice=choice, write_back=ref)
    if st == "awaiting_review":
        _refresh_inbox(job, rs, m)
        d = read_decision(m)
        if not d:
            return {}
        if not d.get("choice"):
            return {"status": "blocked", "reason": d["problem"], "decision": d}
        st = "decided"
        m = dict(m, decision=d)
    if st in ("decided", "writing_back"):
        d = m.get("decision") or {}
        choice = d.get("choice") or m.get("choice") or "matched"
        nst, ref = write_back(job, m, choice, d)
        return {"status": nst, "decision": d or None, "choice": choice, "write_back": ref,
                **({"closed_at": aos.now()} if nst == "closed" else {})}
    return {}


def run_job(job, rs):
    started = 0
    for it in list_items(job):
        item_id = str(it.get(job["list"].get("id_field", "id")) or "")
        if not item_id:
            continue
        mid = _match_id(job, item_id)
        if ctx.get(mid, "reconcile.match"):
            continue                                       # already known: it progresses below
        if started >= NEW_PER_RUN:
            break
        ctx.write({"schema": "reconcile.match", "id": mid, "job": job["name"], "ruleset": rs["name"],
                   "item_id": item_id, "item": it, "status": "gathering", "started_at": aos.now(),
                   "produced_by": _producer()})
        started += 1
    moved = 0
    for st in OPEN:
        for m in ctx.query("reconcile.match", {"job": job["name"], "status": st}):
            try:
                ch = step(job, rs, m)
            except aos.Temporary as e:
                print(f"[reconcile] {m['item_id']}: try again next run — {str(e)[:120]}", flush=True)
                continue
            if ch:
                ctx.update(m["id"], "reconcile.match", **ch)
                moved += 1
    return {"job": job["name"], "started": started, "advanced": moved}


@aos.driver.main
def main():
    rulesets = {r["name"]: r for r in ctx.query("reconcile.ruleset", {"status": "active"})}
    out = []
    for job in ctx.query("reconcile.job", {"status": "active"}):
        rs = rulesets.get(job.get("ruleset"))
        if not rs:
            print(f"[reconcile] job {job.get('name')}: ruleset {job.get('ruleset')!r} is not active — skipped", flush=True)
            continue
        out.append(run_job(job, rs))
    print("[reconcile] " + json.dumps(out), flush=True)
    return out


if __name__ == "__main__":
    aos.driver.run()
