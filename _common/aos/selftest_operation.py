import sys
sys.path.insert(0, __import__("os").path.join(__import__("os").path.dirname(__import__("os").path.abspath(__file__)), ".."))  # this SDK, not a fixed checkout
import aos
from aos import Ctx, ctx

# ctx.operation (ADR-0161): ask the organisation's systems of record for a CATALOGUE operation — file one
# integration.operation_request, get an Operation handle; a key makes it idempotent; outcomes in catalogue terms.
ok = True
def check(label, cond):
    global ok; print(("  ✓ " if cond else "  ✗ ") + label); ok = ok and cond

def reqs(store):
    return [o for o in store.values() if o.get("schema") == "integration.operation_request"]

def _raises(fn, exc):
    try:
        fn(); return False
    except exc:
        return True

print("[in-memory: filing]")
store = {}
cx = Ctx.in_memory(store, tenant="uni")
tok = aos._current.set(cx)
try:
    op = ctx.operation("finance.commit_budget", body={"cost_centre": "CC-7100", "amount": 2500, "reference": "SCH-14"}, key="SCH-14")
    r = reqs(store)
    check("one request filed, status pending", len(r) == 1 and r[0]["status"] == "pending" and op.status == "pending")
    check("it names the CATALOGUE operation and no system", r[0]["operation"] == "finance.commit_budget" and "system" not in r[0])
    import hashlib
    want = "finance-commit-budget-" + hashlib.sha256(b"finance.commit_budget\0SCH-14").hexdigest()[:32]
    check("the id is derived from the exact (operation, key) — stable across retries", op.id == "ds:uni:integration/operation_request/" + want)
    check("the system receives that as the idempotency key", r[0].get("idempotency_key") == want)
    again = ctx.operation("finance.commit_budget", body={"cost_centre": "CC-7100", "amount": 2500, "reference": "SCH-14"}, key="SCH-14")
    check("same key, same request again → the SAME request, nothing new filed", again.id == op.id and len(reqs(store)) == 1)
    try:
        ctx.operation("finance.commit_budget", body={"cost_centre": "CC-7100", "amount": 9999, "reference": "SCH-14"}, key="SCH-14")
        check("same key, different request → refused", False)
    except aos.Permanent as e:
        check("same key, different request → refused (Permanent)", "already used" in str(e))
    ids = {ctx.operation("finance.commit_budget", body={"k": k}, key=k).id for k in ("SCH-14x", "sch_14x", "SCH 14x")}
    check("keys that only differ in case/punctuation stay separate requests", len(ids) == 3)
    long1 = "INV-2026-000123/supplier-acme-industries/line-0001"; long2 = long1[:-1] + "2"
    check("long keys differing at the end stay separate", ctx.operation("finance.commit_budget", body={"k": 1}, key=long1).id
          != ctx.operation("finance.commit_budget", body={"k": 1}, key=long2).id)
    check("operation + key cannot run together (finance.commit + 'budget-x' ≠ finance.commit_budget + 'x')",
          ctx.operation("finance.commit", key="budget-x").id != ctx.operation("finance.commit_budget", key="x").id)
    t1 = ctx.operation("procurement.create_purchase_requisition", body={"lines": (1, 2), 3: "x"}, key="TUP")
    t2 = ctx.operation("procurement.create_purchase_requisition", body={"lines": [1, 2], "3": "x"}, key="TUP")
    check("a retry matches after the JSON round trip (tuple → list, int key → str)", t1.id == t2.id)
    for bad_key in ("", "   "):
        check("an empty key %r → refused" % bad_key, _raises(lambda: ctx.operation("finance.get_budget", key=bad_key), aos.Permanent))
    n0 = len(reqs(store))
    a = ctx.operation("hr.get_employee", params={"employee_id": "W00001"})
    b = ctx.operation("hr.get_employee", params={"employee_id": "W00001"})
    check("without a key every call is a new request", a.id != b.id and len(reqs(store)) == n0 + 2)
    for bad in ("commit_budget", "", None):
        try:
            ctx.operation(bad); check("not a catalogue name %r → refused" % (bad,), False)
        except aos.Permanent:
            check("not a catalogue name %r → refused" % (bad,), True)
    check("observed: OPERATIONS + the write AND read scope", {"finance.commit_budget", "hr.get_employee"} <= aos.OPERATIONS
          and "integration.operation_request" in aos.WRITES and "integration.operation_request" in aos.READS)
    check("pending: not finished, raise_for_outcome → Temporary", not op.finished and _raises(op.raise_for_outcome, aos.Temporary))
    # the runner records the answer → the handle sees it
    rec = dict(store[op.id], status="done", result={"commitment_id": "CMT-000002", "status": "open"})
    store[op.id] = rec
    op.refresh()
    check("refresh() sees the runner's answer", op.ok and op.finished and op.result["commitment_id"] == "CMT-000002")
    check("raise_for_outcome() → the result when done", op.raise_for_outcome() == {"commitment_id": "CMT-000002", "status": "open"})
    f = ctx.operation("hr.add_to_payroll", params={"employee_id": "W1"}, body={"pay_group": "admin"}, key="PAY-W1")
    store[f.id] = dict(store[f.id], status="failed", reason="gave up after 5 attempts")
    f.refresh()
    check("failed → raise_for_outcome raises Permanent (a re-run cannot change it)", _raises(f.raise_for_outcome, aos.Permanent))
    check("the same key returns the failed request (no silent re-file)",
          ctx.operation("hr.add_to_payroll", params={"employee_id": "W1"}, body={"pay_group": "admin"}, key="PAY-W1").status == "failed")
    rf = ctx.operation("hr.add_to_payroll", params={"employee_id": "W1"}, body={"pay_group": "admin"}, key="PAY-W1", retry_failed=True)
    check("retry_failed=True re-files it as pending under the same id", rf.id == f.id and rf.status == "pending" and store[f.id]["status"] == "pending")
    store[f.id] = dict(store[f.id], status="rejected", outcome="invalid")
    check("retry_failed never re-files a REJECTED request", ctx.operation("hr.add_to_payroll", params={"employee_id": "W1"},
          body={"pay_group": "admin"}, key="PAY-W1", retry_failed=True).status == "rejected")
    w = ctx.operation("facilities.provision_it_account", body={"person_id": "P1", "first_name": "A", "last_name": "B", "account_type": "staff"}, key="P1")
    check("wait(0) returns at once while pending", w.wait(timeout_s=0).status == "pending")
finally:
    aos._current.reset(tok)

print("[in-memory: answering like the runner (operations=…)]")
def runner(name, params, body):
    if name == "finance.commit_budget" and body.get("amount", 0) > 10 ** 6:
        return {"status": "rejected", "outcome": "invalid", "reason": "the amount exceeds the budget available"}
    if name == "facilities.provision_it_account":
        return {"status": "waiting"}
    return {"status": "done", "result": {"echo": name}}
store2 = {}
cx2 = Ctx.in_memory(store2, tenant="uni", operations=runner)
tok = aos._current.set(cx2)
try:
    g = ctx.operation("finance.get_budget", params={"cost_centre": "CC-3100"})
    check("a fixture answer is recorded like the runner's", g.ok and store2[g.id]["status"] == "done")
    r = ctx.operation("finance.commit_budget", body={"cost_centre": "CC-1100", "amount": 10 ** 9, "reference": "X"}, key="X")
    check("refused: status rejected, outcome + reason", r.status == "rejected" and r.outcome == "invalid" and "exceeds" in r.reason)
    try:
        r.raise_for_outcome(); check("raise_for_outcome on a refusal → Permanent", False)
    except aos.Permanent as e:
        check("raise_for_outcome on a refusal → Permanent with the outcome", "invalid" in str(e))
    lw = ctx.operation("facilities.provision_it_account", body={"person_id": "P2"}, key="P2")
    check("a late completion stays waiting (not finished)", lw.status == "waiting" and not lw.finished)
finally:
    aos._current.reset(tok)
cx3 = Ctx.in_memory({}, tenant="uni", operations={"finance.get_budget": {"status": "done", "result": {"available": 1}}})
tok = aos._current.set(cx3)
try:
    check("a dict fixture works too", ctx.operation("finance.get_budget", params={"cost_centre": "CC-1"}).result == {"available": 1})
    check("an operation the fixture does not know stays pending", ctx.operation("hr.get_employee", params={"employee_id": "W1"}).status == "pending")
finally:
    aos._current.reset(tok)

print("[broker: the same code over the run token]")
seen, kept = [], {}
def _req(method, path, payload=None, tries=4, **_kw):
    seen.append((method, path, payload))
    if path == "/v1/write":
        kept[payload["id"]] = payload["object"]; return {"stored": "ref"}
    if path == "/v1/read":
        return {"object": kept.get(payload["id"])}
    return {}
cxb = aos._broker_ctx(_req, {}); cxb.tenant = "uni"
tok = aos._current.set(cxb)
try:
    op = ctx.operation("procurement.record_goods_receipt", params={"purchase_order_id": "4500000002"},
                       body={"line_id": "4500000002-00004", "received_quantity": 10}, key="GRN-77")
    w = [s for s in seen if s[1] == "/v1/write"]
    check("POST /v1/write of integration.operation_request", len(w) == 1 and w[0][2]["scope"] == "integration.operation_request"
          and w[0][2]["object"]["operation"] == "procurement.record_goods_receipt" and w[0][2]["object"]["status"] == "pending")
    check("checked first with POST /v1/read (scope integration.operation_request)",
          any(s[1] == "/v1/read" and s[2]["scope"] == "integration.operation_request" and s[2]["id"] == op.id for s in seen))
    n = len(seen)
    again = ctx.operation("procurement.record_goods_receipt", params={"purchase_order_id": "4500000002"},
                          body={"line_id": "4500000002-00004", "received_quantity": 10}, key="GRN-77")
    check("a retry with the key reads, finds it, files nothing", again.id == op.id and not [s for s in seen[n:] if s[1] == "/v1/write"])
    kept[op.id] = dict(kept[op.id], status="rejected", outcome="conflict", reason="the order is not open")
    check("refresh() over the broker sees the outcome", op.refresh().outcome == "conflict" and op.finished and not op.ok)
finally:
    aos._current.reset(tok)

print("✅ ctx.operation PROVEN — catalogue request filed, key-idempotent, outcomes in catalogue terms, in-memory + broker."
      if ok else "❌ ctx.operation FAILED")
sys.exit(0 if ok else 1)
