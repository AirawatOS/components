#!/usr/bin/env python3
"""Operation Runner 0.4.0 (ADR-0161 A2.1): systems as integration.system records + each binding's translation, with
MAPPING_JSON as the fallback per system and per operation. Stand-ins for the broker and the system (no live services).
Run: python3 test_system_records.py"""
import json, os, sys, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run  # noqa: E402

T = "uni"
STORE, SENT = {}, []


def fake_call(path, body=None):
    if path == "/v1/context":
        return {"tenant": T}
    if path == "/v1/write":
        STORE[body["id"]] = json.loads(json.dumps(body["object"])); return {"ok": True}
    if path == "/v1/query":
        f = body.get("filter") or {}
        rows = [o for o in STORE.values() if o.get("schema") == body["scope"] and all(o.get(k) == v for k, v in f.items())]
        return {"results": [{"object": o} for o in sorted(rows, key=lambda o: o["id"])], "next_cursor": None}
    raise AssertionError("unexpected call " + path)


def fake_send(url, method, body, key, secret):
    SENT.append({"url": url, "method": method, "secret": secret})
    return 200, {"data": {"Ref": "B-1", "Amount": 10}}, False


run._call, run._send = fake_call, fake_send
run.time.sleep = lambda s: None

OP = "finance.get_budget"
TRANSLATION = {"method": "GET", "path": "/budgets/{cc}", "path_params": {"cc": "$params.cost_centre"},
               "response": {"item": "data", "fields": {"budget_id": "Ref", "amount": "Amount"}}}
ENV_MAPPING = {"systems": [{"system": "finance", "source_url": "http://old-host/finance", "secret": "OLD_KEY",
                            "operations": {"GetBudget": dict(TRANSLATION, path="/old/{cc}")}}]}


def reset(env=None):
    STORE.clear(); SENT.clear()
    for k in ("MAPPING_JSON", "MAPPING", "SOURCE_URL"):
        os.environ.pop(k, None)
    os.environ.update(env or {})
    cid = "ds:airawat:integration/operation/" + OP
    STORE[cid] = {"schema": "integration.operation", "id": cid, "name": OP, "params": ["cost_centre"], "status": "active"}


def system(name="finance", tenant=T, operations=None, **kw):
    sid = f"ds:{tenant}:integration/system/{name}"
    STORE[sid] = dict({"schema": "integration.system", "id": sid, "name": name, "source_url": "http://new-host/finance",
                       "secret": "FINANCE_API_KEY", "status": "active", **({"operations": operations} if operations else {})}, **kw)


def binding(tenant=T):
    bid = f"ds:{tenant}:integration/binding/{OP}"
    STORE[bid] = {"schema": "integration.binding", "id": bid, "operation": OP, "system": "finance",
                  "component": run.COMPONENT, "system_operation": "GetBudget", "status": "active"}


def ask():
    rid = f"ds:{T}:integration/operation_request/r{len(STORE)}"
    STORE[rid] = {"schema": "integration.operation_request", "id": rid, "operation": OP, "params": {"cost_centre": "CC-1"},
                  "body": {}, "status": "pending", "requested_at": "2026-12-09T00:00:00Z"}
    return rid


class Records(unittest.TestCase):
    def test_records_alone_no_mapping_json(self):
        reset(); system(operations={"GetBudget": TRANSLATION}); binding(); rid = ask()
        run.main()
        self.assertEqual(STORE[rid]["status"], "done", STORE[rid])
        self.assertEqual(STORE[rid]["result"], {"budget_id": "B-1", "amount": 10})
        self.assertEqual((SENT[0]["url"], SENT[0]["secret"]), ("http://new-host/finance/budgets/CC-1", "FINANCE_API_KEY"))

    def test_mapping_json_alone_still_works(self):
        reset({"MAPPING_JSON": json.dumps(ENV_MAPPING)}); binding(); rid = ask()
        run.main()
        self.assertEqual(STORE[rid]["status"], "done")
        self.assertEqual(SENT[0]["url"], "http://old-host/finance/old/CC-1")

    def test_system_record_wins_keeps_env_operation(self):
        """A system record replaces address and key; the operation still comes from MAPPING_JSON (no translation yet)."""
        reset({"MAPPING_JSON": json.dumps(ENV_MAPPING)}); system(); binding(); rid = ask()
        run.main()
        self.assertEqual(STORE[rid]["status"], "done")
        self.assertEqual((SENT[0]["url"], SENT[0]["secret"]), ("http://new-host/finance/old/CC-1", "FINANCE_API_KEY"))

    def test_record_operation_wins_others_kept(self):
        env = {"systems": [dict(ENV_MAPPING["systems"][0], operations=dict(ENV_MAPPING["systems"][0]["operations"],
                                                                            Other={"method": "GET", "path": "/x"}))]}
        reset({"MAPPING_JSON": json.dumps(env)}); system(operations={"GetBudget": TRANSLATION}); binding(); ask()
        run.main()
        self.assertEqual(SENT[0]["url"], "http://new-host/finance/budgets/CC-1")   # the record's translation
        maps = run.merge_mappings(run.load_mappings(), run.systems_from_records(T))
        self.assertEqual(sorted(maps["finance"]["operations"]), ["GetBudget", "Other"])   # MAPPING_JSON's other op kept

    def test_binding_never_carries_the_translation(self):
        """A binding travels in the organisation's package; a translation on it would overwrite production's."""
        reset(); system(operations={"GetBudget": TRANSLATION}); binding()
        self.assertNotIn("translation", STORE[f"ds:{T}:integration/binding/{OP}"])

    def test_other_organisations_records_are_ignored(self):
        reset(); system(tenant="other", source_url="http://evil/finance", operations={"GetBudget": TRANSLATION})
        binding(tenant="other"); rid = ask()
        run.main()
        self.assertEqual(SENT, [])
        self.assertEqual(STORE[rid]["status"], "rejected")                          # not connected in THIS organisation
        self.assertIn("not connected", STORE[rid]["reason"])

    def test_system_without_address_is_skipped(self):
        reset(); system(source_url=None, operations={"GetBudget": TRANSLATION}); binding(); rid = ask()
        run.main()
        self.assertEqual(SENT, []); self.assertEqual(STORE[rid]["status"], "pending")   # nobody here serves it

    def test_retired_system_is_ignored(self):
        reset({"MAPPING_JSON": json.dumps(ENV_MAPPING)}); system(status="retired"); binding(); ask()
        run.main()
        self.assertEqual(SENT[0]["url"], "http://old-host/finance/old/CC-1")

    def test_nothing_configured_says_so(self):
        reset()
        self.assertEqual(run.main(), 0); self.assertEqual(SENT, [])

    def test_builtin_default_not_used_once_records_exist(self):
        reset(); system(operations={"GetBudget": TRANSLATION}); binding()
        systems = run.systems_from_records(T)
        self.assertEqual(run.load_mappings(allow_default=not systems), {})
        self.assertEqual(sorted(run.merge_mappings({}, systems)), ["finance"])


    def test_operation_not_in_the_catalogue_is_refused_not_left_waiting(self):
        """Found on staging: requests for finance.set_invoice_status waited unseen — the catalogue lacked it."""
        reset(); system(operations={"GetBudget": TRANSLATION}); binding()
        rid = "ds:%s:integration/operation_request/x1" % T
        STORE[rid] = {"schema": "integration.operation_request", "id": rid, "operation": "finance.set_invoice_status",
                      "params": {"invoice_id": "INV-1"}, "body": {"status": "approved"}, "status": "pending",
                      "requested_at": "2026-12-09T00:00:00Z"}
        run.main()
        self.assertEqual(STORE[rid]["status"], "rejected")
        self.assertIn("not in the platform's operation catalogue", STORE[rid]["reason"])
        self.assertEqual(SENT, [])

    def test_another_systems_request_is_left_alone(self):
        reset(); system(operations={"GetBudget": TRANSLATION}); binding()
        rid = "ds:%s:integration/operation_request/x2" % T
        STORE[rid] = {"schema": "integration.operation_request", "id": rid, "operation": "GetThing", "system": "elsewhere",
                      "params": {}, "body": {}, "status": "pending", "requested_at": "2026-12-09T00:00:00Z"}
        run.main()
        self.assertEqual(STORE[rid]["status"], "pending")                  # another runner's system: not ours

    def test_empty_catalogue_refuses_nothing(self):
        reset(); STORE.clear(); system(operations={"GetBudget": TRANSLATION})   # no catalogue loaded at all
        rid = "ds:%s:integration/operation_request/x3" % T
        STORE[rid] = {"schema": "integration.operation_request", "id": rid, "operation": "finance.get_budget",
                      "params": {"cost_centre": "CC-1"}, "body": {}, "status": "pending", "requested_at": "2026-12-09T00:00:00Z"}
        run.main()
        self.assertEqual(STORE[rid]["status"], "pending")                  # a catalogue that did not load is not "unknown"

if __name__ == "__main__":
    unittest.main(verbosity=1)
