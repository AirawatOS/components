#!/usr/bin/env python3
"""rule-extract engine: knowledge.document chunks → governance.rule PROPOSALS via the platform's language model.

The guideline→rule compiler — the bridge from the Knowledge track to the Rules track. Confined: reads the document's
sections and asks the model gateway to extract enforceable threshold rules, writing each as a governance.rule with
status="proposed". Every proposal is CITED to the exact source section (chunk_hash — resolvable + tamper-evident) and
inherits the document's legal_force. AI PROPOSES; a person approves before a rule goes live. A rule a person has
reviewed is never overwritten. No synthetic rules: if no model answers, nothing is written.

0.2.0 (standard step 1, ADR-0162): merges the Studio line (0.1.2–0.1.7) with the repository's 0.1.1 hold — rules are
proposed only from a document whose text extraction is complete or whose partial extraction a person approved; all
platform I/O through the aos SDK: fully paged, server-filtered reads (a 5,000-rule cap could hide an approved rule and
reset it to 'proposed'; every chunk of every document was downloaded once per document); a reviewed rule is checked
against its live record before any write; re-linking and progress change only their own fields; provenance names the
real component and version; one document's failure no longer stops the others.
"""
import json, os, re
from datetime import datetime, timezone

from aos import driver, ctx, Permanent, Temporary, Reject

DOC_ID = os.environ.get("DOC_ID")   # a specific doc_id, or (scheduled) documents whose ingest request is 'indexed'
REVIEWED = lambda r: bool(r) and (r.get("status") not in (None, "", "proposed") or r.get("approved_by") or r.get("reviewed_by"))


PROMPT = """Answer IMMEDIATELY with the JSON array — do not deliberate at length; if unsure about a statement, leave it out.
You extract NORMATIVE RULES from an official document so a reviewer can approve them and, where they
are quantitative, a rules engine can enforce them. A normative rule is a threshold, requirement, prohibition, or
permission the document ESTABLISHES — never a definition, heading, background, or mere description.

Document: "{title}" — a {doc_class} issued by {issuer}; legal force: {force}.
Section: {label}
Text:
{text}

Output ONLY a JSON array. For each normative rule, an object with:
  "statement":  the rule in one clear sentence, faithful to the text.
  "rule_type":  one of "threshold" | "requirement" | "prohibition" | "permission".
  "subject":    the thing regulated (e.g. "residential density", "building height", "PM2.5", "fire safety NOC").
  "applies_to": a short "<domain>.<subject>" slug (e.g. "urban.density", "air.quality", "fire.safety").
  "condition":  when/where it applies, or null (e.g. "R1 residential zones", "buildings above 15 m").
  "action":     the mandated action/obligation, or null.
  If the rule is QUANTITATIVE, ALSO give: "metric" (machine name, e.g. "residential_density"),
  "operator" (one of >  >=  <  <=  ==  !=  between), "value" (a number, or [min,max] for between), "unit".
  If it is not quantitative, set metric, operator, value, unit to null.
For air-quality thresholds specifically, use applies_to="air.quality", metric="pm25", unit="µg/m³" and map any
AQI bands to the CPCB PM2.5 breakpoints (Good 0-30, Satisfactory 31-60, Moderate 61-90, Poor 91-120,
Very Poor 121-250, Severe 250+). If the section states no enforceable rule, output []."""


def _norm_value(op, val):
    """governance.rule `value` is a LIST: exactly one number for > >= < <= == !=, exactly two (min, max) for between.
    Numbers given as text ("1,500", "30") are read; anything else (wrong count, words) → None (not written)."""
    vals = val if isinstance(val, list) else [val]
    out = []
    for x in vals:
        if isinstance(x, bool):
            return None
        if isinstance(x, (int, float)):
            out.append(x); continue
        try:
            f = float(str(x).replace(",", "").strip())
        except Exception:
            return None
        out.append(int(f) if f.is_integer() else f)
    if op == "between":
        return sorted(out) if len(out) == 2 else None
    return out if len(out) == 1 else None


def _slug(s):
    s = re.sub(r"[^a-z0-9.]+", ".", (s or "").lower()).strip(".")
    s = re.sub(r"\.{2,}", ".", s)
    return s or None


def _json_array(s):
    m = re.search(r"\[.*\]", s or "", re.S)
    if not m:
        return []
    try:
        return json.loads(m.group(0))
    except Exception:
        return []


def _section_label(loc):
    """Human label for a section from its locator — eId-aware (ADR-0057), legacy-compatible."""
    if loc.get("number"):
        h = loc.get("heading")
        return f"§{loc['number']}" + (f" {h}" if h and str(loc["number"]).count(".") <= 1 else "")
    return loc.get("label") or "section"


def eligible(doc):
    """Rules are proposed only from a document whose text extraction is complete, or whose partial extraction a person
    has approved (extraction_quality.approved_by) — never from text with pages missing, unnoticed (doc-ingest 0.2.5)."""
    q = doc.get("extraction_quality") or {}
    return not q.get("requires_review") or bool(q.get("approved_by"))


def _mine(rows):
    return [r for r in rows if str(r.get("id", "")).startswith("ds:%s:" % ctx.tenant)]


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_document(doc, rq, cap):
    """Re-link existing rules, then extract new proposals for uncovered sections. Returns (new, summary line)."""
    T, now, did = ctx.tenant, _now(), doc["doc_id"]
    cur = ctx.get(doc["current_version"], "knowledge.version") if doc.get("current_version") else None
    if not cur:
        return 0, "%s: no current version yet — doc-chunk-version runs first." % did
    want = {c["chunk_hash"]: c.get("locator", {}) for c in cur.get("chunks", [])}
    recs = {c["chunk_hash"]: c for c in _mine(ctx.query("knowledge.chunk", {"doc_id": did})) if c.get("chunk_hash") in want}
    chunks = [recs[h] for h in want if h in recs and want[h].get("eid") != "front" and want[h].get("label") != "preamble"]
    mine = _mine(ctx.query("governance.rule", {"source.doc": doc["id"]}))

    # (1) RE-LINK existing rules to the current content by their stable eId (ADR-0057) — only the source pin moves.
    eid2hash = {loc.get("eid"): h for h, loc in want.items() if loc.get("eid")}
    relinked = 0
    for r in mine:
        src = dict(r.get("source") or {}); eid = src.get("eid")
        if eid and eid in eid2hash and src.get("chunk_hash") != eid2hash[eid]:
            src.update(chunk_hash=eid2hash[eid], doc_version=cur["id"])
            ctx.update(r["id"], "governance.rule", valid_from=now, asserted_at=now, source=src)
            relinked += 1

    # (2) EXTRACT only for sections no rule covers yet (by eId, or by chunk_hash for sections without one).
    covered = {e for e in ((r.get("source") or {}).get("eid") for r in mine) if e}
    covered_h = {h for h in ((r.get("source") or {}).get("chunk_hash") for r in mine) if h}
    todo = [c for c in chunks if c.get("locator", {}).get("eid") not in covered and c.get("chunk_hash") not in covered_h]
    focus = [f.strip().lower() for f in ((rq or {}).get("focus") or os.environ.get("EXTRACT_FOCUS") or "").split(",") if f.strip()]
    if (rq or {}).get("max_extract"):
        cap = int(rq["max_extract"])
    if focus:                                                 # the sections that mention the topic
        hit = [c for c in todo if any(f in (c.get("text") or "").lower() for f in focus)]
        print("  %s: %d of %d sections mention %s" % (did, len(hit), len(todo), focus))
        todo = hit
    if len(todo) > cap:
        stride = len(todo) / cap
        print("  %s: %d uncovered sections; sampling %d evenly (MAX_EXTRACT_CHUNKS)." % (did, len(todo), cap))
        todo = [todo[int(i * stride)] for i in range(cap)]
    n = skipped = kept = refused = 0; model = None
    prov = ctx.component.provenance()
    max_tokens = int(os.environ.get("EXTRACT_MAX_TOKENS") or 2500)
    for ch in todo:
        loc = ch.get("locator", {}); label = _section_label(loc); eid = loc.get("eid")
        prompt = PROMPT.format(title=doc.get("title"), doc_class=doc.get("doc_class", "document"),
                               issuer=doc.get("issuer"), force=doc.get("legal_force"), label=label, text=ch.get("text", ""))
        try:
            res = ctx.complete([{"role": "user", "content": prompt}], max_tokens=max_tokens)
        except Permanent as e:                                # this section is refused (too large, content refused):
            refused += 1                                      # skip it — the others still get their proposals
            print("    %s: refused by the model — skipped (%s)" % (label[:60], str(e)[:100]), flush=True)
            continue
        except Reject as e:                                   # outage, or no chat provider / grant: retry next run
            raise Temporary("the language model did not answer (%s) — configure a chat provider, or retry" % str(e)[:120])
        model, receipt = res.get("model"), res.get("receipt")   # ADR-0058: the interaction receipt
        items = _json_array(res.get("content", ""))
        print("    %s: %d item(s) from the model%s" % (label[:60], len(items),
              "" if (res.get("content") or "").strip() else " (no answer — budget spent reasoning)"), flush=True)
        for i, r in enumerate(items):
            if not isinstance(r, dict):
                continue
            rtype = (r.get("rule_type") or "").lower(); statement = (r.get("statement") or "").strip()
            if rtype not in ("threshold", "requirement", "prohibition", "permission") or not statement:
                continue
            quant = r.get("operator") in (">", ">=", "<", "<=", "==", "!=", "between") and r.get("value") is not None and r.get("metric")
            val = _norm_value(r.get("operator"), r.get("value")) if quant else None
            if val is None:                                   # governance.rule needs metric + operator + value
                skipped += 1; continue
            subject = r.get("subject") or label
            applies = _slug(r.get("applies_to")) or ("air.quality" if r.get("metric") == "pm25" else "document.norm")
            rid = "extracted-%s-%s-%d" % (did, re.sub(r"[^a-z0-9]+", "-", str(eid or label).lower()).strip("-"), i)
            oid = "ds:%s:governance/rule/%s" % (T, rid)
            if REVIEWED(ctx.get(oid, "governance.rule")):     # the live record — a person's decision is kept
                kept += 1; continue
            obj = {"schema": "governance.rule", "id": oid, "rule_id": rid,
                   "title": statement[:120], "statement": statement, "rule_type": rtype,
                   "applies_to": applies, "subject": subject, "stage": subject,
                   "metric": r.get("metric"), "operator": r.get("operator"), "value": val, "unit": r.get("unit"),
                   "condition": r.get("condition"), "proposed_action": r.get("action") or "",
                   "binding": doc.get("legal_force", "advisory"), "authority": doc.get("issuer"),
                   "status": "proposed", "scope": {"jurisdiction": (doc.get("jurisdiction") or {}).get("level", "national")},
                   "evaluable": True,
                   "source": {"doc": doc["id"], "doc_class": doc.get("doc_class"), "chunk_hash": ch["chunk_hash"],
                              "eid": eid, "uri": loc.get("uri"), "doc_version": cur["id"],
                              "citation": "%s, %s" % (doc.get("title"), label), "derived_via": receipt},
                   "produced_by": dict(prov, model=model), "tenant": T}
            ctx.write({k: v for k, v in obj.items() if v is not None}, valid_from=now, asserted_at=now)
            n += 1
    if rq:                                                    # hand the request back to doc-ingest (it records 'done')
        try:
            live = ctx.get(rq["id"], "knowledge.ingest_request") or {}
            if live.get("status") == "indexed":               # only if nobody moved it on meanwhile; counts from the live record
                ctx.update(rq["id"], "knowledge.ingest_request", valid_from=now, asserted_at=now, status="rules_proposed", updated_at=now,
                           counts=dict(live.get("counts") or {}, rules_extracted=n))
            else:
                print("  %s: request %s is now %r — left as it is" % (did, rq["id"], live.get("status")))
        except Reject as e:                                   # best-effort — progress must never lose extracted rules
            print("  %s: could not record progress on %s (%s) — the rules above were written" % (did, rq["id"], str(e)[:80]))
    return n, ("%s: re-linked %d rule(s); extracted %d new (model %s); %d not quantitative; %d reviewed kept; "
               "%d section(s) refused by the model; %d sections already covered." % (
                   did, relinked, n, model, skipped, kept, refused, len(covered | covered_h)))


@driver.main
def main():
    if not ctx.tenant:
        raise Permanent("no organisation for this run (the broker's /v1/context) — refusing to write")
    reqs = {}
    if DOC_ID:
        targets = _mine(ctx.query("knowledge.document", {"doc_id": DOC_ID}))
        if not targets:
            raise Permanent("no knowledge.document %r" % DOC_ID)
    else:                                                     # scheduled: documents whose ingest request is 'indexed'
        for q in _mine(ctx.query("knowledge.ingest_request", {"status": "indexed"})):
            if q.get("doc_id"):
                reqs[q["doc_id"]] = q
        targets = [d for did in reqs for d in _mine(ctx.query("knowledge.document", {"doc_id": did}))]
        if not targets:
            print("no indexed ingest requests waiting for norm extraction."); return 0
    cap = int(os.environ.get("MAX_EXTRACT_CHUNKS", "60"))
    grand = held = failed = temporary = 0
    for doc in targets:
        if not eligible(doc):
            held += 1
            q = doc.get("extraction_quality") or {}
            print("  %s: held — partial text extraction not yet approved (pages: %s)" % (
                doc.get("doc_id"), q.get("failed_pages") or q.get("unexpected_empty_pages")))
            continue
        try:
            n, line = extract_document(doc, reqs.get(doc["doc_id"]), cap)
            grand += n; print("  " + line, flush=True)
        except Permanent as e:
            failed += 1; print("  %s: FAILED — %s" % (doc.get("doc_id"), e), flush=True)
        except (Temporary, Reject) as e:
            temporary += 1; print("  %s: will retry next run — %s" % (doc.get("doc_id"), str(e)[:200]), flush=True)
    print("%s %s · %d new PROPOSED rule(s) across %d document(s); %d held for review, %d failed, %d to retry." % (
        ctx.component.id, ctx.component.version, grand, len(targets), held, failed, temporary))
    if temporary and temporary == len(targets) - held:
        raise Temporary("every document hit a temporary error")
    return 0


if __name__ == "__main__":
    raise SystemExit(driver.run())
