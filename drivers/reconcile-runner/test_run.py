"""reconcile-runner, end to end against an in-memory registry and simulated systems (answers in catalogue terms, as
the Operation Runner records them). Covers: list → gather → match → AI note → Task Inbox decision → write-back →
closed; slow systems (pending across runs); a refused source (not_found → the check reports it); a failed source
(retried, then blocked with the reason); a repeat run files nothing new; the AI being unavailable; a decision that
picks no listed choice.
Run: python3 test_run.py"""
import copy, json, os, sys, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "_common"))
sys.path.insert(0, HERE)
import aos                                   # noqa: E402
import run                                   # noqa: E402

JOB = json.load(open(os.path.join(HERE, "config", "job.supplier-invoices.json")))
RS = json.load(open(os.path.join(HERE, "config", "ruleset.invoice-3-way.json")))
T = "uni-dev"

# --- three invoices: clean, over-billed quantity, no goods receipt for one line ---------------------------------
INVOICES = [
    {"invoice_id": "INV-1", "supplier_id": "SUP-1", "supplier_reference": "SUP-1/1", "purchase_order_id": "PO-1", "total": 1000.0, "status": "received"},
    {"invoice_id": "INV-2", "supplier_id": "SUP-1", "supplier_reference": "SUP-1/2", "purchase_order_id": "PO-2", "total": 1200.0, "status": "received"},
    {"invoice_id": "INV-3", "supplier_id": "SUP-2", "supplier_reference": "SUP-2/1", "purchase_order_id": "PO-3", "total": 500.0, "status": "received"},
]
LINES = {"INV-1": [{"line_id": "L1", "purchase_order_line_id": "P1", "description": "Toner", "quantity": 10, "unit_price": 100.0, "amount": 1000.0}],
         "INV-2": [{"line_id": "L2", "purchase_order_line_id": "P2", "description": "Chairs", "quantity": 12, "unit_price": 100.0, "amount": 1200.0}],
         "INV-3": [{"line_id": "L3", "purchase_order_line_id": "P3", "description": "Lamps", "quantity": 5, "unit_price": 100.0, "amount": 500.0}]}
PO_LINES = {"PO-1": [{"line_id": "P1", "quantity": 10, "unit_price": 100.0}],
            "PO-2": [{"line_id": "P2", "quantity": 10, "unit_price": 100.0}],
            "PO-3": [{"line_id": "P3", "quantity": 5, "unit_price": 100.0}]}
RECEIPTS = {"PO-1": [{"line_id": "P1", "received_quantity": 10}], "PO-2": [{"line_id": "P2", "received_quantity": 10}], "PO-3": []}
SUPPLIERS = {"SUP-1": {"supplier_id": "SUP-1", "status": "active"}, "SUP-2": {"supplier_id": "SUP-2", "status": "active"}}


class Systems:
    """Answers operations like the Operation Runner would. `hold` = operations left pending (answered later)."""
    def __init__(self, hold=(), refuse=None, fail=None):
        self.hold, self.refuse, self.fail = set(hold), dict(refuse or {}), dict(fail or {})
        self.calls, self.written = [], []

    def __call__(self, name, params, body):
        self.calls.append((name, json.dumps(params, sort_keys=True), json.dumps(body, sort_keys=True)))
        if name in self.hold:
            return None
        key = params.get("invoice_id") or params.get("purchase_order_id") or params.get("supplier_id")
        if (name, key) in self.refuse:
            return {"status": "rejected", "outcome": self.refuse[(name, key)], "reason": "no such record"}
        if (name, key) in self.fail:
            return {"status": "failed", "reason": self.fail[(name, key)]}
        return {"status": "done", "result": self.answer(name, params, body)}

    def answer(self, name, p, b):
        if name == "finance.list_invoices":
            return {"items": [dict(i) for i in INVOICES if i["status"] == b.get("status")], "total": 3, "truncated": False}
        if name == "finance.get_invoice":
            return next(dict(i) for i in INVOICES if i["invoice_id"] == p["invoice_id"])
        if name == "finance.get_invoice_lines":
            return {"items": copy.deepcopy(LINES[p["invoice_id"]]), "total": 1, "truncated": False}
        if name == "procurement.get_purchase_order":
            return {"purchase_order_id": p["purchase_order_id"], "status": "received"}
        if name == "procurement.get_purchase_order_lines":
            return {"items": copy.deepcopy(PO_LINES[p["purchase_order_id"]]), "truncated": False}
        if name == "procurement.get_goods_receipt":
            return {"items": copy.deepcopy(RECEIPTS[p["purchase_order_id"]]), "truncated": False}
        if name == "procurement.get_supplier":
            return dict(SUPPLIERS[p["supplier_id"]])
        if name == "finance.set_invoice_status":
            self.written.append((p["invoice_id"], b["status"], b.get("note")))
            return {"invoice_id": p["invoice_id"], "status": b["status"]}
        raise AssertionError("unexpected operation " + name)


def setup_store():
    store = {}
    for o in (dict(RS, id=f"ds:{T}:reconcile/ruleset/invoice-3-way"), dict(JOB, id=f"ds:{T}:reconcile/job/supplier-invoices")):
        store[o["id"]] = o
    return store


def run_once(store, systems, ai=None):
    cx = aos.Ctx.in_memory(store, tenant=T, operations=systems)
    _kget = cx._kget                                  # like the broker: a read by id is allowed only in the scope of
    def strict(oid, scope=None):                      # the record's type (the grant names record types, not domains)
        obj = store.get(oid)
        if obj is not None and scope != obj.get("schema"):
            raise aos.Reject(f"broker POST /v1/read → 403: capability: scope {scope!r} does not cover {obj.get('schema')!r}")
        return _kget(oid, scope)
    cx._kget = strict
    if ai is not None:
        cx._caps["complete"] = ai
    tok = aos._current.set(cx)
    try:
        return run.main()
    finally:
        aos._current.reset(tok)


def matches(store):
    return {o["item_id"]: o for o in store.values() if o.get("schema") == "reconcile.match"}


def answer_pending(store, systems):
    """The Operation Runner's later run: answer every pending request."""
    for o in list(store.values()):
        if o.get("schema") == "integration.operation_request" and o.get("status") == "pending":
            store[o["id"]] = dict(o, status="done", result=systems.answer(o["operation"], o["params"], o["body"]))


def decide(store, item_id, choice, rationale="", selected=None):
    """A finance officer picks a choice in the Task Inbox (what the decision service writes)."""
    m = matches(store)[item_id]
    sel = selected or next(k for k, v in m["options"].items() if v == choice)
    did = f"ds:{T}:decision/{item_id}"
    store[did] = {"schema": "governance.decision", "id": did, "task": m["task"], "outcome": "selected", "selected": sel,
                  "authority": f"user://{T}/officer", "rationale": rationale, "decided_at": "2026-12-08T12:00:00Z"}
    store[m["task"]] = dict(store[m["task"]], status="done", decision=did)


AI_OK = lambda msgs, n: {"content": "Twelve chairs were invoiced but ten were received. Check the delivery note.", "model": "test-model"}


class Runner(unittest.TestCase):
    def test_end_to_end(self):
        store, sys_ = setup_store(), Systems()
        run_once(store, sys_, AI_OK)
        m = matches(store)
        self.assertEqual(set(m), {"INV-1", "INV-2", "INV-3"})
        self.assertEqual(m["INV-1"]["status"], "closed"); self.assertEqual(m["INV-1"]["choice"], "matched")
        self.assertEqual(m["INV-2"]["status"], "awaiting_review"); self.assertEqual(m["INV-3"]["status"], "awaiting_review")
        # what the reviewer reads is plain words; the structured findings keep the check ids
        self.assertIn("Chairs: invoice quantity 12 vs receipt received quantity 10 — 2 more (20%)", m["INV-2"]["summary"])
        self.assertIn("no receipt line found", m["INV-3"]["summary"]); self.assertIn("Needs review:", m["INV-3"]["summary"])
        self.assertNotIn("quantity_over_received", m["INV-2"]["summary"])
        checks = {f["check"] for ln in m["INV-2"]["result"]["lines"] for f in ln["findings"]}
        self.assertIn("quantity_over_received", checks)
        inbox = [o for o in store.values() if o.get("schema") == "platform.inbox_item" and "inv-2" in o["id"]][0]
        self.assertEqual((inbox["source"], inbox["body"]), ("Reconcile Runner", m["INV-2"]["summary"]))
        self.assertEqual(sys_.written, [("INV-1", "approved", "Matched to the purchase order and goods receipts.")])
        # the review task: a select decision for the reviewer role, three choices, the match + the AI note as subjects
        task = store[m["INV-2"]["task"]]
        self.assertEqual((task["decision_kind"], task["assignee"], len(task["options"])), ("select", f"role://{T}/finance.finance-officer", 3))
        self.assertEqual([m["INV-2"]["options"][o] for o in task["note_required_for"]], ["approve_with_variance"])
        note = store[m["INV-2"]["ai_note"]]
        self.assertEqual((note["method"], note["narrative_model"]), ("model", "test-model")); self.assertIn("Twelve chairs", note["rationale"])
        case = store[task["case"]]                                              # every task is in a case
        self.assertEqual((case["schema"], case["status"], case["subjects"]), ("platform.case", "open", [m["INV-2"]["id"]]))
        self.assertIn(m["INV-2"]["id"], note["evidence"])
        self.assertTrue(any(o.get("schema") == "platform.inbox_item" and o["ref"] == task["id"] for o in store.values()))
        # the officer decides; the next run writes back and closes
        decide(store, "INV-2", "hold", "Asked the supplier for the delivery note.")
        decide(store, "INV-3", "reject", "No goods received.")
        run_once(store, sys_, AI_OK)
        m = matches(store)
        self.assertEqual({k: v["status"] for k, v in m.items()}, {"INV-1": "closed", "INV-2": "closed", "INV-3": "closed"})
        self.assertEqual(m["INV-2"]["decision"]["by"], f"user://{T}/officer")
        self.assertIn(("INV-2", "on_hold", "Asked the supplier for the delivery note."), sys_.written)
        self.assertIn(("INV-3", "rejected", "No goods received."), sys_.written)
        # sources recorded: every part's operation request id
        self.assertEqual(sorted(m["INV-1"]["sources"]), ["invoice.header", "invoice.lines", "order.header", "order.lines",
                                                         "receipt.lines", "supplier.header"])

    def test_repeat_runs_ask_nothing_twice(self):
        store, sys_ = setup_store(), Systems()
        run_once(store, sys_, AI_OK); n_req = sum(1 for o in store.values() if o.get("schema") == "integration.operation_request")
        tasks = sum(1 for o in store.values() if o.get("schema") == "platform.task")
        run_once(store, sys_, AI_OK); run_once(store, sys_, AI_OK)
        self.assertEqual(n_req, sum(1 for o in store.values() if o.get("schema") == "integration.operation_request"))
        self.assertEqual(tasks, sum(1 for o in store.values() if o.get("schema") == "platform.task"))
        self.assertEqual(len(sys_.written), 1)                              # INV-1 written back once

    def test_slow_systems_resume_across_runs(self):
        store, sys_ = setup_store(), Systems(hold={"finance.list_invoices"})
        run_once(store, sys_, AI_OK)
        self.assertEqual(matches(store), {})                                # the list is not back yet
        answer_pending(store, sys_)
        sys_.hold = {"procurement.get_goods_receipt"}
        run_once(store, sys_, AI_OK)
        self.assertEqual({v["status"] for v in matches(store).values()}, {"gathering"})   # waiting for receipts
        answer_pending(store, sys_)
        sys_.hold = set()
        run_once(store, sys_, AI_OK)
        self.assertEqual(matches(store)["INV-1"]["status"], "closed")

    def test_not_found_source_is_reported_by_the_checks(self):
        store, sys_ = setup_store(), Systems(refuse={("procurement.get_purchase_order", "PO-1"): "not_found",
                                                     ("procurement.get_purchase_order_lines", "PO-1"): "not_found"})
        run_once(store, sys_, AI_OK)
        m = matches(store)["INV-1"]
        self.assertEqual(m["status"], "awaiting_review")
        self.assertIn("• no order found", m["summary"]); self.assertIn("no order line found", m["summary"])

    def test_failed_source_retried_then_blocked_with_reason(self):
        store, sys_ = setup_store(), Systems(fail={("procurement.get_supplier", "SUP-2"): "system unreachable"})
        for _ in range(4):
            run_once(store, sys_, AI_OK)
            for o in list(store.values()):                                 # the runner fails the re-filed request again
                if o.get("schema") == "integration.operation_request" and o.get("operation") == "procurement.get_supplier" \
                        and o["params"].get("supplier_id") == "SUP-2" and o.get("status") == "pending":
                    store[o["id"]] = dict(o, status="failed", reason="system unreachable")
        m = matches(store)["INV-3"]
        self.assertEqual(m["status"], "blocked"); self.assertIn("system unreachable", m["reason"])
        self.assertEqual(matches(store)["INV-1"]["status"], "closed")        # other items are not held up

    def test_ai_unavailable_still_routes_the_case(self):
        def broken(msgs, n):
            raise aos.Reject("no model")
        store, sys_ = setup_store(), Systems()
        run_once(store, sys_, broken)
        m = matches(store)["INV-2"]
        self.assertEqual(m["status"], "awaiting_review")
        self.assertIsNone(m.get("ai_note"))                                     # no empty AI note is written
        self.assertEqual(store[m["task"]]["subjects"], [m["id"]])

    def test_decision_without_a_listed_choice_blocks(self):
        store, sys_ = setup_store(), Systems()
        run_once(store, sys_, AI_OK)
        decide(store, "INV-2", None, selected="ds:uni-dev:governance/recommendation/something-else")
        run_once(store, sys_, AI_OK)
        m = matches(store)["INV-2"]
        self.assertEqual(m["status"], "blocked"); self.assertIn("did not select", m["reason"])
        self.assertNotIn(("INV-2", "on_hold", None), sys_.written)

    def test_variance_approval_without_a_note_blocks(self):
        store, sys_ = setup_store(), Systems()
        run_once(store, sys_, AI_OK)
        decide(store, "INV-2", "approve_with_variance", "")
        run_once(store, sys_, AI_OK)
        m = matches(store)["INV-2"]
        self.assertEqual(m["status"], "blocked"); self.assertIn("needs a note", m["reason"])
        self.assertFalse(any(w[0] == "INV-2" for w in sys_.written))

    def test_inactive_ruleset_skips_the_job(self):
        store, sys_ = setup_store(), Systems()
        rid = f"ds:{T}:reconcile/ruleset/invoice-3-way"; store[rid] = dict(store[rid], status="retired")
        self.assertEqual(run_once(store, sys_, AI_OK), [])
        self.assertEqual(sys_.calls, [])





class PlainWords(unittest.TestCase):
    """What the reviewer reads: a check's own `message` wins; otherwise a plain default; old items are re-worded."""
    def test_message_template_from_the_ruleset(self):
        c = {"id": "q", "kind": "compare", "left": "invoice.quantity", "right": "receipt.received_quantity",
             "message": "{line}: invoiced {left}, but only {right} received ({difference} more)"}
        f = {"check": "q", "severity": "exception", "left": 5, "right": 4, "difference": 1}
        self.assertEqual(run.describe(f, c, {"description": "Office chairs"}), "Office chairs: invoiced 5, but only 4 received (1 more)")
        self.assertIn("Office chairs: invoice quantity 5 vs receipt received quantity 4 — 1 more", run.describe(f, dict(c, message=None), {"description": "Office chairs"}))
        self.assertEqual(run.describe(f, dict(c, message="{nope}"), None), "invoice quantity 5 vs receipt received quantity 4 — 1 more")   # a bad template falls back

    def test_old_items_are_reworded_once(self):
        store, sysm = setup_store(), Systems()
        run_once(store, sysm, AI_OK); answer_pending(store, sysm); run_once(store, sysm, AI_OK)
        inbox = [o for o in store.values() if o.get("schema") == "platform.inbox_item"][0]
        inbox.update(body="exception: quantity_over_received — invoice.quantity 12 vs receipt.received_quantity 10"); inbox.pop("source", None)
        run_once(store, sysm, AI_OK)
        self.assertEqual(inbox_now := store[inbox["id"]]["source"], "Reconcile Runner")
        self.assertIn("Needs review:", store[inbox["id"]]["body"]); self.assertNotIn("quantity_over_received", store[inbox["id"]]["body"])

class Manifest(unittest.TestCase):
    """Every record type the runner writes or reads must be declared — the broker refuses anything else (found on
    staging: platform.case was written but not declared)."""
    def test_every_written_type_is_declared(self):
        import re
        src = open(os.path.join(HERE, "run.py")).read()
        meta = open(os.path.join(HERE, "meta.yaml")).read()
        written = set(re.findall(r'ctx\.write\(\{"schema": "([a-z_.]+)"', src))
        writes = set(re.search(r"(?m)^writes: \[(.*)\]", meta).group(1).replace(" ", "").split(","))
        scoped = set(re.findall(r"verb: write, +scope: ([a-z_.]+)", meta))
        self.assertTrue(written, "found no writes")
        self.assertEqual(written - writes, set(), "written but not in `writes`")
        self.assertEqual(written - scoped, set(), "written but no write scope")
        self.assertEqual(writes, scoped, "`writes` and the write scopes differ")

    def test_every_read_scope_is_declared(self):
        import re
        src = open(os.path.join(HERE, "run.py")).read()
        meta = open(os.path.join(HERE, "meta.yaml")).read()
        read = set(re.findall(r'ctx\.(?:get|update)\([^)]*?"([a-z_]+\.[a-z_]+)"', src)) | set(re.findall(r'ctx\.query\("([a-z_.]+)"', src))
        reads = set(re.search(r"(?m)^reads: \[(.*)\]", meta).group(1).replace(" ", "").split(","))
        scoped = set(re.findall(r"verb: read, +scope: ([a-z_.]+)", meta))
        self.assertTrue(read)
        self.assertEqual(read - reads, set(), "read but not in `reads`")
        self.assertEqual(read - scoped, set(), "read but no read scope")

class Settings(unittest.TestCase):
    """A declared setting left blank arrives as "" (Studio Test, installs): that is the default, not a crash."""
    def tearDown(self):
        os.environ.pop("X_N", None)

    def test_blank_or_missing_is_the_default(self):
        self.assertEqual(run.int_setting("X_N", 10), 10)
        for blank in ("", "  "):
            os.environ["X_N"] = blank
            self.assertEqual(run.int_setting("X_N", 10), 10)

    def test_a_number_is_used(self):
        os.environ["X_N"] = " 25 "
        self.assertEqual(run.int_setting("X_N", 10), 25)

    def test_not_a_whole_number_names_the_setting(self):
        for bad in ("ten", "2.5", "0", "-3"):
            os.environ["X_N"] = bad
            with self.assertRaises(SystemExit) as cm:
                run.int_setting("X_N", 10)
            self.assertIn("X_N", str(cm.exception))

    def test_module_loads_with_a_blank_setting(self):
        import importlib
        os.environ["RECONCILE_NEW_PER_RUN"] = ""
        try:
            self.assertEqual(importlib.reload(run).NEW_PER_RUN, 10)
        finally:
            os.environ.pop("RECONCILE_NEW_PER_RUN", None); importlib.reload(run)

if __name__ == "__main__":
    unittest.main(verbosity=1)
