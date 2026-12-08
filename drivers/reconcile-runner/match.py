"""Generic match-reconcile (gap G-16): compare one item's documents from two or three sources by a RULESET.

Pure: no I/O, no clock, no model. The same ruleset and documents always give the same result, so a result can be
re-checked later and the AI note (made elsewhere) can never change it.

documents = {
  "<source>": {"header": {...}, "lines": [{...}, ...]},   # any number of sources; a missing source = None
}
ruleset = {
  "name": "invoice-3-way", "version": "0.1.0",
  "primary": "invoice",                                   # the source whose lines are checked
  "join":    {"invoice": "purchase_order_line_id", "order": "line_id", "receipt": "line_id"},
  "sum":     {"receipt": ["received_quantity"]},          # several lines with one key → these fields are added up
  "header_checks": [ {id, kind, severity, ...}, ... ],
  "line_checks":   [ {id, kind, severity, ...}, ... ],
}
Check kinds
  header: present {source} · field_in {source, field, values} · field_not_in {…} · sum_equals {source, field,
          lines_field, abs_tol} · not_seen {key: [fields]} (duplicate: the caller passes the keys already matched)
  line:   present {source} · compare {left: "src.field", op: "<=" | ">=" | "==", right: "src.field",
          tolerance?: {pct, abs}} · product_equals {field, of: [a, b], abs_tol}
severity: "exception" | "note". A check whose inputs are missing is SKIPPED (another check reports the absence).
Result: {"status": matched | matched_with_notes | exception, "exceptions", "notes", "header": [...], "lines": [...],
         "ruleset": "name@version"} — only checks that did not pass are listed, each with its numbers.
"""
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
