"""reconcile-runner (gap G-16, L4 / UNI-036): reconcile items from an organisation's systems, by configuration.

Generic: what is reconciled, from which systems, with which checks, and who reviews come from the organisation's
records — `reconcile.job` (the work and its sources) and `reconcile.ruleset` (the checks) — never from this code.

Each run, for every active job:
  1. LIST the work through a catalogue operation (keyed per hour, so a repeat run within the hour asks once).
  2. GATHER each item's documents through catalogue operations, each with a key fixed per item and part, so the
     same question is never asked twice and a run can stop anywhere and resume.
  3. MATCH with the ruleset (match.py: deterministic, no AI).
  4. EXPLAIN an exception with the model — advisory only, it cannot change the result; if the model is unavailable
     the case says so and still goes ahead.
  5. ROUTE the exception to the reviewer role as a Task Inbox decision with the job's choices.
  6. When decided (or matched), WRITE BACK the outcome through the job's write operation, then close.

One `reconcile.match` record per item carries the state, the sources used (operation request ids), the findings,
the AI note, the decision and the write-back, versioned on every change.
"""
import hashlib, json, re, sys, os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aos                                        # noqa: E402
from aos import ctx                               # noqa: E402
from match import reconcile                       # noqa: E402

OPEN = ("gathering", "awaiting_review", "decided", "writing_back")
NEW_PER_RUN = int(os.environ.get("RECONCILE_NEW_PER_RUN", "10"))   # new items started per job per run (gentle on systems)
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
def route(job, m, result, note_id):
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
               "title": title, "body": _summary(result), "ref": tid, "kind": "task", "status": "unread",
               "created_at": aos.now()})
    return tid, opts, cid


def _fmt(t, m, result):
    vals = dict(m["item"], item_id=m["item_id"], exceptions=result["exceptions"], notes=result["notes"])
    try:
        return t.format(**vals)
    except (KeyError, IndexError, ValueError):
        return t


def _summary(result):
    fs = result["header"] + [f for ln in result["lines"] for f in ln["findings"]]
    lines = [f"{f['severity']}: {f['check']} — {f.get('detail', '')}" for f in fs[:12]]
    return "\n".join(lines + ([f"… and {len(fs) - 12} more"] if len(fs) > 12 else []))


# ---- 6. decision and write-back --------------------------------------------------------------------------------
def read_decision(m):
    task = ctx.get(m["task"]) or {}
    if task.get("status") != "done" or not task.get("decision"):
        return None
    d = ctx.get(task["decision"]) or {}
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
                  key_fields=_key_fields(rs, docs), summary=_summary(result), matched_at=aos.now())
        if result["status"] == "exception":
            note = explain(job, m, result)
            tid, opts, cid = route(job, m, result, note)
            return dict(ch, status="awaiting_review", ai_note=note, task=tid, case=cid, options=opts,
                        note_required=[c["id"] for c in job["review"]["choices"] if c.get("note_required")])
        choice = "matched"
        nst, ref = write_back(job, dict(m, summary=ch["summary"]), choice)
        return dict(ch, status=nst, choice=choice, write_back=ref)
    if st == "awaiting_review":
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
        if ctx.get(mid):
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
                ctx.update(m["id"], **ch)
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
