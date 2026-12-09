#!/usr/bin/env python3
"""ADR-0161 S5 conformance: EVERY catalogue operation, through the real runner (0.3.0), a stand-in broker (each
system's own key, injected by name; optionally a read-only key) and the real simulators in their vendor formats,
configured only by mappings/simulated-systems.json + catalogue.json + bindings.json.

Per operation: a valid request completes and its result carries ONLY catalogue field names (no vendor name leaks).
Plus: rule breaks → invalid / conflict; read-only client → not_permitted; unknown id → not_found; a temporary failure
is retried and a resend never applies twice; late completion → waiting → done, or refused with the system's reason.
The same cases, pointed at a real system's mapping, prove that binding. Run:
  SIM_DIR=<airawatos>/services/sim-systems python3 test_conformance_s5.py"""
import copy, json, os, re, socket, sys, tempfile, threading, unittest, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SIM = os.environ.get("SIM_DIR") or os.path.join(HERE, "../../../sim-wt/services/sim-systems")
if not os.path.isfile(os.path.join(SIM, "app.py")):
    print("SKIP: sim-systems not found — set SIM_DIR to airawatos/services/sim-systems"); sys.exit(0)
MAP = os.path.join(HERE, "mappings")
CAT = json.load(open(os.path.join(MAP, "catalogue.json")))
BIND = json.load(open(os.path.join(MAP, "bindings.json")))
SYSMAP = json.load(open(os.path.join(MAP, "simulated-systems.json")))
SYSTEMS = [m["system"] for m in SYSMAP["systems"]]


def free():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


SP, BP = free(), free()
KEYS = {m["secret"]: "key-" + m["system"] for m in SYSMAP["systems"]}
env = {"DATA_DIR": tempfile.mkdtemp(), "PORT": str(SP), "SIM_TIMEOUT_S": "0.2", "SIM_LATER_SCALE": "0"}
for m in SYSMAP["systems"]:
    n = m["system"].upper().replace("-", "_")
    env["SIM_KEY_" + n] = "key-" + m["system"]; env["SIM_KEY_%s_READONLY" % n] = "ro-" + m["system"]
os.environ.update(env)
sys.path.insert(0, SIM); import app as sim  # noqa
sim.SYSTEMS.update(sim.load_systems())
for s in sim.SYSTEMS.values():
    s.faults["latency_ms"] = [0, 0]
    for o, _ in s.ops:                               # late failures only when a test asks (X-Sim-Fault: later-fail)
        if o.get("completes_later"):
            o["completes_later"]["failure_rate"] = 0
threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", SP), sim.H).serve_forever, daemon=True).start()

STORE, MODE = {}, {"fault": None, "fault_times": 0, "read_only": False, "lose_answer": 0}


class Broker(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, b):
        d = json.dumps(b).encode(); self.send_response(code); self.send_header("Content-Length", str(len(d))); self.end_headers(); self.wfile.write(d)

    def do_GET(self):
        if self.path == "/v1/context":
            return self._send(200, {"tenant": "uni"})

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/fetch":
            m = (b.get("method") or "GET").upper(); h = b.get("headers") or {}
            if m != "GET" and not h.get("Idempotency-Key"):
                return self._send(428, {"detail": "a write must carry an Idempotency-Key"})
            name = (b.get("inject") or {}).get("name")
            if name not in KEYS:
                return self._send(400, {"detail": "no secret %r for this component" % name})
            key = KEYS[name] if not MODE["read_only"] else KEYS[name].replace("key-", "ro-")
            fw = {"Authorization": "Bearer " + key, **{k: v for k, v in h.items() if k in ("Idempotency-Key", "If-Match", "Content-Type")}}
            if MODE["fault"] and MODE["fault_times"] > 0:
                fw["X-Sim-Fault"] = MODE["fault"]; MODE["fault_times"] -= 1
            url = b["url"].replace("http://sim-systems:8120", "http://127.0.0.1:%d" % SP)
            req = urllib.request.Request(url, method=m, headers=fw, data=json.dumps(b.get("body") or {}).encode() if m != "GET" else None)
            try:
                r = urllib.request.urlopen(req, timeout=5); st, body, hd = r.status, r.read().decode(), r.headers
            except urllib.error.HTTPError as e:
                st, body, hd = e.code, e.read().decode(), e.headers
            if MODE["lose_answer"] > 0:
                MODE["lose_answer"] -= 1
                return self._send(200, {"upstream_status": 504, "body": "", "headers": {}})
            return self._send(200, {"upstream_status": st, "body": body,
                                    "headers": {k.lower(): v for k, v in hd.items() if k.lower() in ("idempotent-replayed",)}})
        if self.path == "/v1/write":
            STORE[b["id"]] = json.loads(json.dumps(b["object"])); return self._send(200, {"ok": True})
        if self.path == "/v1/query":
            f = b.get("filter") or {}
            rows = [o for o in STORE.values() if o["schema"] == b["scope"] and all(o.get(k) == v for k, v in f.items())]
            return self._send(200, {"results": [{"object": o} for o in sorted(rows, key=lambda o: o["id"])], "next_cursor": None})


threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", BP), Broker).serve_forever, daemon=True).start()
RUNMAP = copy.deepcopy(SYSMAP)
for m in RUNMAP["systems"]:
    if m.get("paging"): m["paging"]["page_size"] = 7    # small pages: every list read really spans several pages
os.environ.update({"AIRAWAT_API": "http://127.0.0.1:%d" % BP, "RUN_TOKEN": "t", "MAX_ATTEMPTS": "4",
                   "MAPPING_JSON": json.dumps(RUNMAP), "MAX_PER_RUN": "500"})
sys.path.insert(0, HERE); import run  # noqa
run.time.sleep = lambda s: None
for c in CAT:
    STORE[c["id"]] = c
for b in BIND:
    bid = "ds:uni:integration/binding/" + b["operation"]
    STORE[bid] = dict(b, schema="integration.binding", id=bid, status="active")
if os.environ.get("CONFORMANCE_FROM") == "records":            # ADR-0161 A2.1: the SAME suite, the mapping as records
    sys.path.insert(0, os.path.join(HERE, "mappings")); from to_records import records_from_mapping  # noqa
    os.environ.pop("MAPPING_JSON", None)
    _rec = records_from_mapping(RUNMAP, [o for o in STORE.values() if o.get("schema") == "integration.binding"])
    assert not _rec["unmatched"], _rec["unmatched"]
    for s_ in _rec["systems"]:
        STORE["ds:uni:integration/system/" + s_["name"]] = dict(s_, id="ds:uni:integration/system/" + s_["name"])
    for b_ in _rec["bindings"]:
        STORE[b_["id"]] = b_
DB = {n: s.db for n, s in sim.SYSTEMS.items()}
# vendor key names that are NOT catalogue words (where the two happen to agree — room_id, booking_id — they may appear)
VENDOR_ONLY = {"grant_ref", "project_ref", "publication_ref", "ethics_ref", "application_ref", "mms_id", "asset_tag", "sys_id",
               "number", "cmid", "userid", "courseid", "user_primary_id", "pi_worker_ref", "request_number", "short_description",
               "caller_ref", "install_status", "item_status", "loan_status", "request_status", "publication_year"}
N = [0]


def ask(op, params=None, body=None):
    N[0] += 1; rid = "ds:uni:integration/operation_request/c%04d" % N[0]
    STORE[rid] = {"schema": "integration.operation_request", "id": rid, "operation": op, "params": params or {},
                  "body": body or {}, "status": "pending", "requested_at": "2026-12-06T00:%02d:%02dZ" % (N[0] // 60 % 60, N[0] % 60)}
    return rid


def run_all():
    import contextlib, io
    with contextlib.redirect_stdout(io.StringIO()):
        run.main()


def first(system, entity, **where):
    return next(r for r in DB[system][entity] if all(r.get(k) == v for k, v in where.items()))


def valid_cases():
    """A valid request for every catalogue operation, from the shared synthetic population."""
    stu = first("sis", "student", status="active")["student_id"]
    app_ = first("admissions", "application", stage="UNDER_REVIEW")["applicationId"]
    app2 = [a for a in DB["admissions"]["application"] if a["stage"] == "SUBMITTED"][0]["applicationId"]
    sub = DB["lms"]["submission"][0]
    w = first("hrms", "worker", status="ACTIVE")["workerId"]
    vac = first("hrms", "position", filled=False)["positionId"]
    inv = DB["finance"]["supplierInvoice"][0]["invoiceNo"]
    paid = first("finance", "supplierInvoice", statusCode="PAID")["invoiceNo"]
    fa = next(a for a in DB["finance"]["feeAccount"] if a["balance"] > 100)
    po_open = first("procurement", "purchaseOrder", Status="Open")
    line = first("procurement", "poLine", PONumber=po_open["PONumber"])
    po_rcv = first("procurement", "purchaseOrder", Status="Received")["PONumber"]
    grant = DB["research"]["grant"][0]["grant_ref"]
    proj = next(p["project_ref"] for p in DB["research"]["project"]
                if not any(e["project_ref"] == p["project_ref"] and e["status"] == "submitted" for e in DB["research"]["ethics_application"]))
    eth = DB["research"]["ethics_application"][0]["ethics_ref"]
    doc = DB["dms"]["document"][0]["Id"]
    room = first("facilities", "room", bookable=True)["room_id"]
    bib = next(i["mms_id"] for i in DB["library"]["item"])
    fined = {f["user_primary_id"] for f in DB["library"]["fee"] if f["status"] == "ACTIVE"}
    patron = next(s["student_id"] for s in DB["sis"]["student"] if s["student_id"] not in fined)
    loaner = DB["library"]["loan"][0]["user_primary_id"]
    return {
        "education.get_application": ({"application_id": app_}, {}),
        "education.search_applications": ({}, {"status": "under_review", "intake": "2027-FALL"}),
        "education.update_application_status": ({"application_id": app2}, {"status": "under_review"}),
        "education.create_admission_offer": ({"application_id": app_}, {"offer_type": "conditional", "conditions": "IELTS 6.0", "expires_on": "2027-03-31"}),
        "education.log_enquiry": ({}, {"channel": "web", "subject": "Fees", "contact_email": "a@mail.example"}),
        "education.get_enquiry": ({"enquiry_id": DB["admissions"]["enquiry"][0]["enquiryId"]}, {}),
        "education.get_course": ({"course_id": DB["lms"]["course"][0]["courseid"]}, {}),
        "education.get_learning_activity": ({"activity_id": sub["cmid"]}, {}),
        "education.get_assessment_results": ({"student_id": sub["userid"]}, {}),
        "education.list_submissions": ({"activity_id": sub["cmid"]}, {}),
        "education.record_assessment_result": ({"activity_id": sub["cmid"]}, {"student_id": sub["userid"], "grade": 1}),
        "finance.get_budget": ({"cost_centre": "CC-3100"}, {}),
        "finance.check_budget_availability": ({"cost_centre": "CC-3100"}, {"amount": 1000}),
        "finance.get_invoice": ({"invoice_id": inv}, {}),
        "finance.get_invoice_lines": ({"invoice_id": inv}, {}),
        "finance.list_invoices": ({}, {"status": "on_hold"}),
        "finance.get_payment_status": ({"invoice_id": paid}, {}),
        "finance.set_invoice_status": ({"invoice_id": first("finance", "supplierInvoice", statusCode="RCVD")["invoiceNo"]},
                                       {"status": "approved", "note": "Matched to the purchase order and goods receipts."}),
        "finance.get_fee_account": ({"student_id": fa["studentNo"]}, {}),
        "finance.commit_budget": ({}, {"cost_centre": "CC-3100", "amount": 1000, "reference": "TEST-1"}),
        "finance.record_fee_payment": ({"account_id": fa["accountNo"]}, {"amount": 100, "method": "card", "paid_on": "2026-12-06"}),
        "finance.create_payment_request": ({}, {"payee_name": "Scholar A", "amount": 500, "cost_centre": "CC-7100", "purpose": "Award"}),
        "hr.get_employee": ({"employee_id": w}, {}),
        "hr.search_employees": ({}, {"department": "Library"}),
        "hr.get_leave_balance": ({"employee_id": w}, {}),
        "hr.get_candidate": ({"candidate_id": DB["hrms"]["candidate"][0]["candidateId"]}, {}),
        "hr.create_employee_record": ({}, {"name": "New Hire", "position_id": vac, "start_date": "2027-01-04", "employment_type": "employee"}),
        "hr.request_leave": ({"employee_id": w}, {"leave_type": "annual", "start_date": "2026-12-20", "end_date": "2026-12-21", "days": 2}),
        "hr.add_to_payroll": ({"employee_id": w}, {"pay_group": "admin", "annual_salary": 90000, "bank_account_reference": "BANK-REF-1"}),
        "procurement.get_supplier": ({"supplier_id": "SUP-0001"}, {}),
        "procurement.get_purchase_order": ({"purchase_order_id": po_open["PONumber"]}, {}),
        "procurement.get_purchase_order_lines": ({"purchase_order_id": po_open["PONumber"]}, {}),
        "procurement.list_open_purchase_orders": ({}, {}),
        "procurement.get_goods_receipt": ({"purchase_order_id": po_rcv}, {}),
        "procurement.create_purchase_requisition": ({}, {"cost_centre": "CC-4100", "description": "Laptops", "quantity": 5, "estimated_unit_price": 3000, "requested_by": "it-svc", "needed_by": "2027-01-15"}),
        "procurement.record_goods_receipt": ({"purchase_order_id": po_open["PONumber"]}, {"line_id": line["LineId"], "received_quantity": 1, "received_on": "2026-12-06"}),
        "research.get_grant": ({"grant_id": grant}, {}),
        "research.get_research_project": ({"project_id": DB["research"]["project"][0]["project_ref"]}, {}),
        "research.get_publication_records": ({}, {"year": 2025}),
        "research.get_ethics_application": ({"ethics_application_id": eth}, {}),
        "research.create_grant_application": ({}, {"title": "Desalination", "funder": "National Research Fund", "principal_investigator_id": w, "requested_amount": 200000}),
        "research.submit_ethics_application": ({}, {"project_id": proj, "risk_level": "low", "involves_human_participants": True}),
        "documents.search_documents": ({}, {"library": "contracts"}),
        "documents.get_document": ({"document_id": doc}, {}),
        "documents.get_document_metadata": ({"document_id": doc}, {}),
        "documents.store_document": ({}, {"title": "Award letter", "library": "correspondence", "content_type": "Letter", "file_name": "award-1.pdf"}),
        "facilities.get_asset": ({"asset_id": DB["facilities"]["asset"][0]["asset_tag"]}, {}),
        "facilities.check_room_availability": ({"room_id": room}, {"from": "2026-12-08T00:00", "to": "2026-12-15T00:00"}),
        "facilities.get_ticket": ({"ticket_id": DB["facilities"]["ticket"][0]["number"]}, {}),
        "facilities.create_maintenance_request": ({}, {"summary": "AC not cooling", "category": "hvac", "location": "Library", "requested_by": w}),
        "facilities.create_it_service_request": ({}, {"summary": "Cannot log in", "category": "access", "requested_by": w}),
        "facilities.book_room": ({"room_id": room}, {"start": "2027-01-05T09:00", "end": "2027-01-05T10:00", "booked_for": "sa-svc"}),
        "facilities.provision_it_account": ({}, {"person_id": "W-NEW-1", "first_name": "New", "last_name": "Hire", "account_type": "staff"}),
        "library.search_catalogue": ({}, {"language": "ar"}),
        "library.get_resource_availability": ({"title_id": bib}, {}),
        "library.get_borrowing_record": ({"patron_id": loaner}, {}),
        "library.get_fees": ({"patron_id": loaner}, {}),
        "library.place_hold": ({"patron_id": patron}, {"title_id": bib, "pickup_location": "main"}),
    }


def finish_waiting(rid):
    """Make a waiting request due and run again (the simulator settles immediately: SIM_LATER_SCALE=0)."""
    STORE[rid]["wait"]["next_check_at"] = "2000-01-01T00:00:00Z"
    run_all()


def declared_fields(opname):
    b = next(x for x in BIND if x["operation"] == opname)
    m = next(x for x in SYSMAP["systems"] if x["system"] == b["system"])
    return set((m["operations"][b["system_operation"]].get("response") or {}).get("fields") or {})


class Conformance(unittest.TestCase):
    def test_00_every_operation_has_a_case_and_a_binding(self):
        cases = valid_cases()
        self.assertEqual(sorted(cases), sorted(c["name"] for c in CAT))
        self.assertEqual(sorted(b["operation"] for b in BIND), sorted(c["name"] for c in CAT))

    def test_01_every_operation_completes_in_catalogue_terms(self):
        rids = {op: ask(op, *pb) for op, pb in valid_cases().items()}
        run_all()
        for op, rid in rids.items():
            r = STORE[rid]
            if r["status"] == "waiting":
                finish_waiting(rid); r = STORE[rid]
            with self.subTest(op=op):
                self.assertEqual(r["status"], "done", (op, r.get("reason"), r.get("last_error")))
                res = r["result"]
                rows = res["items"] if "items" in res else [res]
                want = declared_fields(op)
                for row in rows:
                    self.assertTrue(set(row) <= want, (op, set(row) - want))
                    bad = [k for k in row if not re.match(r"^[a-z][a-z0-9_]*$", k) or k in VENDOR_ONLY]
                    self.assertFalse(bad, (op, "vendor names in the result", bad))  # no vendor field name leaks
                if "items" not in res:
                    self.assertTrue(any(v not in (None, "") for v in res.values()), (op, res))

    def test_02_translation_examples(self):
        r = STORE[self._done("hr.get_leave_balance", {"employee_id": first("hrms", "worker")["workerId"]}, {"leave_type": "annual"})]
        b = first("hrms", "leaveBalance", workerId=first("hrms", "worker")["workerId"], leaveType="ANNUAL")
        self.assertEqual(r["result"]["items"][0]["available_days"], b["hoursAvailable"] / 8)       # hours → days
        inv = DB["finance"]["supplierInvoice"][3]
        r = STORE[self._done("finance.get_invoice", {"invoice_id": inv["invoiceNo"]})]
        d, m, y = inv["invoiceDate"].split("/")
        self.assertEqual(r["result"]["invoice_date"], "%s-%s-%s" % (y, m, d))                      # DD/MM/YYYY → ISO
        self.assertIn(r["result"]["status"], ("received", "approved", "on_hold", "paid"))           # RCVD… → words
        t = DB["facilities"]["ticket"][0]
        r = STORE[self._done("facilities.get_ticket", {"ticket_id": t["number"]})]
        self.assertEqual(r["result"]["status"], {1: "new", 2: "in_progress", 3: "on_hold", 6: "resolved", 7: "closed"}[t["state"]])
        r = STORE[self._done("finance.check_budget_availability", {"cost_centre": "CC-1100"}, {"amount": 10 ** 9})]
        self.assertIs(r["result"]["sufficient"], False)
        rid = self._done("procurement.list_open_purchase_orders")
        self.assertEqual(len(STORE[rid]["result"]["items"]), sum(1 for p in DB["procurement"]["purchaseOrder"] if p["Status"] == "Open"))
        self.assertTrue(all(p["status"] == "open" for p in STORE[rid]["result"]["items"]))          # every page, translated
        rid = self._done("finance.list_invoices", {}, {})
        self.assertEqual(len(STORE[rid]["result"]["items"]), len(DB["finance"]["supplierInvoice"]))  # page-number paging
        for op, body, want in (                                                                    # every paging style, all pages
                ("documents.search_documents", {"library": "contracts"}, sum(1 for d in DB["dms"]["document"] if d["Library"] == "Contracts")),
                ("research.get_publication_records", {"year": 2025}, sum(1 for x in DB["research"]["publication"] if x["year"] == 2025)),
                ("education.search_applications", {"status": "submitted"}, sum(1 for a in DB["admissions"]["application"] if a["stage"] == "SUBMITTED")),
                ("hr.search_employees", {"status": "active"}, sum(1 for w in DB["hrms"]["worker"] if w["status"] == "ACTIVE")),
                ("library.search_catalogue", {"language": "ar"}, sum(1 for b in DB["library"]["bib"] if b["language"] == "ara"))):
            with self.subTest(list=op):
                rid = self._done(op, {}, body)
                self.assertEqual(len(STORE[rid]["result"]["items"]), min(want, 200), op)

    def _done(self, op, params=None, body=None):
        rid = ask(op, params, body); run_all()
        self.assertEqual(STORE[rid]["status"], "done", STORE[rid].get("reason")); return rid

    def _expect(self, op, params, body, want):
        rid = ask(op, params, body); run_all(); r = STORE[rid]
        self.assertEqual((r["status"], r.get("outcome")), ("rejected", want), (op, r.get("reason"), r.get("last_error")))
        self.assertTrue(r["reason"]); return r

    def test_03_rule_breaks_are_rejected_with_the_systems_reason(self):
        r = self._expect("finance.commit_budget", {}, {"cost_centre": "CC-1100", "amount": 10 ** 9, "reference": "X"}, "invalid")
        self.assertIn("exceeds the budget available", r["reason"])
        self._expect("finance.create_payment_request", {}, {"payee_name": "x", "amount": 60000, "cost_centre": "CC-1100", "purpose": "p"}, "invalid")
        closed = first("procurement", "purchaseOrder", Status="Closed")
        ln = first("procurement", "poLine", PONumber=closed["PONumber"])
        self._expect("procurement.record_goods_receipt", {"purchase_order_id": closed["PONumber"]}, {"line_id": ln["LineId"], "received_quantity": 1}, "conflict")
        w = first("hrms", "worker")["workerId"]
        self._expect("hr.request_leave", {"employee_id": w}, {"leave_type": "annual", "start_date": "2027-01-01", "end_date": "2027-03-01", "days": 400}, "invalid")
        b = first("facilities", "booking")
        self._expect("facilities.book_room", {"room_id": b["room_id"]}, {"start": b["start"], "end": b["end"], "booked_for": "x"}, "conflict")
        fined = first("library", "fee", status="ACTIVE")["user_primary_id"]
        self._expect("library.place_hold", {"patron_id": fined}, {"title_id": DB["library"]["bib"][0]["mms_id"], "pickup_location": "main"}, "conflict")
        self._expect("education.update_application_status", {"application_id": first("admissions", "application", stage="REJECTED")["applicationId"]},
                      {"status": "offered"}, "conflict")
        self._expect("finance.set_invoice_status", {"invoice_id": first("finance", "supplierInvoice", statusCode="PAID")["invoiceNo"]},
                      {"status": "rejected", "note": "x"}, "conflict")                    # a paid invoice cannot be rejected

    def test_04_unknown_records_are_not_found(self):
        for op, params in (("finance.get_invoice", {"invoice_id": "NOPE"}), ("hr.get_employee", {"employee_id": "NOPE"}),
                           ("procurement.get_purchase_order", {"purchase_order_id": "NOPE"}), ("facilities.get_ticket", {"ticket_id": "NOPE"}),
                           ("documents.get_document", {"document_id": "NOPE"}), ("research.get_grant", {"grant_id": "NOPE"})):
            with self.subTest(op=op):
                self._expect(op, params, {}, "not_found")

    def test_05_a_read_only_client_is_not_permitted_to_write(self):
        MODE["read_only"] = True
        try:
            self._expect("finance.commit_budget", {}, {"cost_centre": "CC-1100", "amount": 1, "reference": "RO"}, "not_permitted")
            self._expect("facilities.create_it_service_request", {}, {"summary": "x", "category": "email", "requested_by": "W00001"}, "not_permitted")
            self._done("finance.get_budget", {"cost_centre": "CC-1100"})                    # reads still work
        finally:
            MODE["read_only"] = False

    def test_06_temporary_failure_is_retried_and_a_resend_never_applies_twice(self):
        before = first("finance", "budget", costCentreCode="CC-2300")["availableAmount"]
        MODE.update(fault="error", fault_times=2)
        rid = ask("finance.commit_budget", {}, {"cost_centre": "CC-2300", "amount": 700, "reference": "RETRY"}); run_all()
        self.assertEqual(STORE[rid]["status"], "done", STORE[rid].get("reason"))
        MODE.update(lose_answer=1)                                                           # applied, answer lost
        rid2 = ask("finance.commit_budget", {}, {"cost_centre": "CC-2300", "amount": 300, "reference": "LOST"}); run_all()
        if STORE[rid2]["status"] != "done":
            run_all()
        self.assertTrue(STORE[rid2]["status"] == "done" and STORE[rid2].get("replayed"), STORE[rid2])
        self.assertEqual(first("finance", "budget", costCentreCode="CC-2300")["availableAmount"], before - 1000)   # once each

    def test_07_late_completion_succeeds_or_is_refused_with_the_reason(self):
        rid = ask("facilities.provision_it_account", {}, {"person_id": "W-LATE-1", "first_name": "A", "last_name": "B", "account_type": "staff"})
        run_all()
        self.assertEqual(STORE[rid]["status"], "waiting"); self.assertTrue(STORE[rid]["wait"]["reference"].startswith("RITM"))
        run_all(); self.assertEqual(STORE[rid]["status"], "waiting")                         # not due yet: not polled
        finish_waiting(rid)
        self.assertEqual((STORE[rid]["status"], STORE[rid]["result"]["status"]), ("done", "active"))
        MODE.update(fault="later-fail", fault_times=1)
        rid = ask("facilities.provision_it_account", {}, {"person_id": "W-LATE-2", "first_name": "C", "last_name": "D", "account_type": "staff"})
        run_all(); finish_waiting(rid)
        self.assertEqual(STORE[rid]["status"], "rejected"); self.assertIn("directory sync failed", STORE[rid]["reason"])

    def test_08_missing_catalogue_field_is_refused_before_anything_is_sent(self):
        n = len(sim.SYSTEMS["finance"].db["commitment"])
        rid = ask("finance.commit_budget", {}, {"cost_centre": "CC-1100", "amount": 5})
        run_all()
        self.assertEqual(STORE[rid]["status"], "rejected"); self.assertIn("missing reference", STORE[rid]["reason"])
        self.assertEqual(len(sim.SYSTEMS["finance"].db["commitment"]), n)


if __name__ == "__main__":
    unittest.main(verbosity=1)
