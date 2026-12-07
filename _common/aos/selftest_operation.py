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
    check("the id is derived from the key (stable across retries)", op.id == "ds:uni:integration/operation_request/finance-commit-budget-sch-14")
    check("the key goes to the system as the idempotency key", r[0].get("idempotency_key") == "finance-commit-budget-sch-14")
    again = ctx.operation("finance.commit_budget", body={"cost_centre": "CC-7100", "amount": 2500, "reference": "SCH-14"}, key="SCH-14")
    check("same key, same request again → the SAME request, nothing new filed", again.id == op.id and len(reqs(store)) == 1)
    try:
        ctx.operation("finance.commit_budget", body={"cost_centre": "CC-7100", "amount": 9999, "reference": "SCH-14"}, key="SCH-14")
        check("same key, different request → refused", False)
    except aos.Permanent as e:
        check("same key, different request → refused (Permanent)", "already used" in str(e))
    a = ctx.operation("hr.get_employee", params={"employee_id": "W00001"})
    b = ctx.operation("hr.get_employee", params={"employee_id": "W00001"})
    check("without a key every call is a new request", a.id != b.id and len(reqs(store)) == 3)
    for bad in ("commit_budget", "", None):
        try:
            ctx.operation(bad); check("not a catalogue name %r → refused" % (bad,), False)
        except aos.Permanent:
            check("not a catalogue name %r → refused" % (bad,), True)
    check("observed: OPERATIONS + the write scope", {"finance.commit_budget", "hr.get_employee"} <= aos.OPERATIONS
          and "integration.operation_request" in aos.WRITES)
    check("pending: not finished, raise_for_outcome → Temporary", not op.finished and _raises(op.raise_for_outcome, aos.Temporary))
    # the runner records the answer → the handle sees it
    rec = dict(store[op.id], status="done", result={"commitment_id": "CMT-000002", "status": "open"})
    store[op.id] = rec
    op.refresh()
    check("refresh() sees the runner's answer", op.ok and op.finished and op.result["commitment_id"] == "CMT-000002")
    check("raise_for_outcome() → the result when done", op.raise_for_outcome() == {"commitment_id": "CMT-000002", "status": "open"})
    w = ctx.operation("facilities.provision_it_account", body={"person_id": "P1", "first_name": "A", "last_name": "B", "account_type": "staff"}, key="P1")
    check("wait(0) returns at once while pending", w.wait(timeout_s=0).status == "pending")
finally:
    aos._current.reset(tok)

print("[in-memory: answering like the runner (operations=…)]")
answers = {"finance.get_budget": {"status": "done", "result": {"cost_centre": "CC-3100", "available": 972000}},
           "finance.commit_budget": lambda: None}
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
