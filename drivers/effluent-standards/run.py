#!/usr/bin/env python3
"""effluent-standards — load a BENCHMARK REGISTER of discharge standards into `water.effluent_standard`, one record per
source profile (a general rule, an STP notification, a judicial order, a regulator's sheet or filing, a laboratory header).

Input (STANDARDS_FILE_ID, a JSON file in the filestore): {register: {name, edition}, profiles: [{key, name, authority,
instrument, instrument_type, issued_on, jurisdiction, applies_to, disposal_route, area_category, status, citation, notes,
limits: [{parameter, label, unit, basis, comparator: lt|le|max|range|text, min, max, level, condition, text, note}]}]}.
Limits are kept EXACTLY as published — comparator, basis, unit, level and condition — never merged, averaged or
"harmonised"; a parameter absent from a profile is not specified (not zero). No limit lives in this code.
Idempotent: one record per profile key; a new register edition updates the same records (history is kept by the registry).
"""
import os, re, json
from aos import driver, ctx

CMP = {"lt", "le", "max", "range", "text"}
TYPES = {"general_rule", "notification", "judicial_order", "regulator_sheet", "regulator_filing", "laboratory_header", "consent", "other"}


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def standard_rows(doc, tenant, source=None, now=None):
    """Register JSON -> (rows, problems). Pure (testable). A malformed limit is reported, never guessed."""
    reg = doc.get("register") or {}
    rows, problems, seen = [], [], set()
    for p in doc.get("profiles") or []:
        key = str(p.get("key") or "").strip()
        if not re.match(r"^[a-z0-9-]+$", key) or key in seen:
            problems.append("profile key %r missing, malformed or duplicated" % key); continue
        seen.add(key)
        lims = []
        for i, l in enumerate(p.get("limits") or []):
            c = l.get("comparator")
            if c not in CMP or not re.match(r"^[a-z0-9_]+$", str(l.get("parameter") or "")):
                problems.append("%s limit %d: bad parameter/comparator" % (key, i)); continue
            if c in ("lt", "le", "max") and _num(l.get("max")) is None or c == "range" and (_num(l.get("min")) is None or _num(l.get("max")) is None) \
               or c == "text" and not l.get("text"):
                problems.append("%s limit %d (%s): value missing for comparator %s" % (key, i, l.get("parameter"), c)); continue
            lims.append({k: v for k, v in {
                "parameter": l["parameter"], "label": l.get("label"), "unit": l.get("unit"), "basis": l.get("basis"), "comparator": c,
                "min": _num(l.get("min")), "max": _num(l.get("max")), "level": l.get("level") or "limit",
                "condition": l.get("condition"), "text": l.get("text"), "note": l.get("note")}.items() if v is not None})
        itype = p.get("instrument_type") if p.get("instrument_type") in TYPES else "other"
        rows.append({k: v for k, v in {
            "schema": "water.effluent_standard", "id": "ds:%s:water/effluent_standard/%s" % (tenant, key), "tenant": tenant,
            "key": key, "name": p.get("name") or key, "authority": p.get("authority"), "instrument": p.get("instrument"),
            "instrument_type": itype, "issued_on": p.get("issued_on"), "effective_from": p.get("effective_from"),
            "effective_to": p.get("effective_to"), "jurisdiction": p.get("jurisdiction"), "applies_to": p.get("applies_to"),
            "disposal_route": p.get("disposal_route"), "area_category": p.get("area_category"), "status": p.get("status"),
            "citation": p.get("citation"), "notes": p.get("notes") or [],
            "register": {"name": reg.get("name"), "edition": reg.get("edition")} if reg else None,
            "limits": lims, "source": source, "observed_at": now}.items() if v is not None})
    return rows, problems


@driver.main
def run():
    T = ctx.tenant
    fid = os.environ.get("STANDARDS_FILE_ID", "").strip()
    if not T or not fid:
        print("FAIL: need the run tenant and STANDARDS_FILE_ID (the benchmark register JSON in the filestore)."); return 1
    raw = ctx.file.get(fid)
    if not raw:
        print("FAIL: STANDARDS_FILE_ID %s not found in the filestore." % fid); return 1
    doc = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
    rows, problems = standard_rows(doc, T, os.environ.get("SOURCE"), ctx.now() if hasattr(ctx, "now") else None)
    for p in problems:
        print("[effluent-standards] SKIPPED: " + p)
    if not rows:
        print("FAIL: no valid profiles in the register."); return 1
    wrote = ctx.write_many(rows) or 0
    print("[effluent-standards] register %r edition %s: %d profiles, %d limits written (%d skipped)"
          % ((doc.get("register") or {}).get("name"), (doc.get("register") or {}).get("edition"), wrote,
             sum(len(r["limits"]) for r in rows), len(problems)))
    return 0 if not problems else 2


if __name__ == "__main__":
    driver.run()
