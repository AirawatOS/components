#!/usr/bin/env python3
"""Operation Runner 0.3.0 — the review's failure scenarios (components #29), each reproduced with stand-ins for the
broker and the system (no live services):
  an interrupted send is resent once, never 'failed' unasked · an unreadable vendor value still ends DONE · a late
  answer is checked once more past the deadline · broker 429/5xx are temporary · offset paging follows the vendor's
  next and keeps one copy of a repeated item · '..' cannot be a path value · unknown codes / unreadable dates are
  refused, not sent · time zones honoured · truncated lists say so · only the mapped message is stored · GETs carry
  no Idempotency-Key · a waiting request whose mapping lost its completion fails with the reference
Run: python3 test_runner_review_fixes.py"""
import json, os, sys, time, unittest, urllib.error, io

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run  # noqa: E402

STORE, SENT = {}, []


def fake_call(path, body=None):
    if path == "/v1/write":
        STORE[body["id"]] = json.loads(json.dumps(body["object"])); return {"ok": True}
    raise AssertionError("unexpected call " + path)


run._call = fake_call
run.time.sleep = lambda s: None


def system(answers):
    """answers: list of (status, body) returned in order; records every send."""
    seq = list(answers)
    def _send(url, method, body, key, secret):
        SENT.append({"url": url, "method": method, "body": body, "key": key})
        st, out = seq.pop(0) if len(seq) > 1 else seq[0]
        return st, out, False
    run._send = _send


M = {"system": "fin", "source_url": "http://sim/fin", "secret": "FIN_KEY",
     "errors": {"code": "error.code", "message": "error.detail"},
     "paging": {"style": "offset", "offset_param": "offset", "limit_param": "limit", "next": "Next", "total": "Count", "page_size": 3},
     "operations": {
         "Commit": {"method": "POST", "path": "/commitments", "tries": 3,
                    "request": {"amount": "$body.amount", "kind": {"from": "$body.kind", "codes": {"normal": "N"}}, "on": {"from": "$body.on", "date": "epoch"}},
                    "response": {"item": "data", "fields": {"id": "id", "when": {"from": "when", "date": "epoch"}, "n": {"from": "n", "round": 0}}}},
         "Get": {"method": "GET", "path": "/things/{tid}", "path_params": {"tid": "$params.thing_id"}, "response": {"fields": {"id": "id"}}},
         "List": {"method": "GET", "path": "/things", "response": {"items": "Results", "fields": {"id": "id"}, "all_pages": True, "max_items": 5}},
         "Late": {"method": "POST", "path": "/late", "response": {"fields": {"ref": "ref", "state": "state"}},
                  "completion": {"when_status": [202], "reference": "ref", "poll": {"path": "/late/{ref}"}, "field": "state",
                                 "done": ["OK"], "failed": ["NO"], "every_s": 60, "max_s": 600}}}}


def req(op, status="pending", **kw):
    rid = "ds:t:integration/operation_request/r%d" % (len(STORE) + 1)
    r = dict({"schema": "integration.operation_request", "id": rid, "operation": op, "params": {}, "body": {}, "status": status}, **kw)
    STORE[rid] = r
    return r


class Fixes(unittest.TestCase):
    def setUp(self):
        STORE.clear(); SENT.clear()

    def test_interrupted_send_is_resent_once_even_at_max_attempts(self):
        r = req("Commit", status="sent", attempts=5, body={"amount": 1, "kind": "normal"})
        system([(200, {"data": {"id": "C1"}})])
        out = run.run_one(r, M, "http://sim/fin", 5, "Commit")
        self.assertEqual((out, len(SENT), STORE[r["id"]]["status"]), ("done", 1, "done"))

    def test_unreadable_vendor_value_still_ends_done(self):
        r = req("Commit", body={"amount": 1, "kind": "normal"})
        system([(201, {"data": {"id": "C2", "when": 1e20, "n": float("nan")}})])
        out = run.run_one(r, M, "http://sim/fin", 5, "Commit")
        self.assertEqual(out, "done"); self.assertEqual(STORE[r["id"]]["result"]["id"], "C2")
        self.assertEqual(len(SENT), 1)                                  # never resent

    def test_late_answer_checked_once_more_past_the_deadline(self):
        r = req("Late", status="waiting", idempotency_key="k",
                wait={"reference": "L1", "checks": 3, "next_check_at": "2000-01-01T00:00:00Z", "deadline": "2000-01-01T00:00:00Z"})
        system([(200, {"ref": "L1", "state": "OK"})])
        self.assertEqual(run.run_one(r, M, "http://sim/fin", 5, "Late"), "done")
        self.assertEqual(len(SENT), 1)
        r2 = req("Late", status="waiting", wait={"reference": "L2", "deadline": "2000-01-01T00:00:00Z"})
        system([(200, {"ref": "L2", "state": "BUSY"})])
        self.assertEqual(run.run_one(r2, M, "http://sim/fin", 5, "Late"), "failed")
        self.assertIn("L2", STORE[r2["id"]]["reason"]); self.assertIn("not confirmed", STORE[r2["id"]]["reason"])

    def test_waiting_without_completion_config_fails_with_the_reference(self):
        m = json.loads(json.dumps(M)); m["operations"]["Late"].pop("completion")
        r = req("Late", status="waiting", wait={"reference": "L3", "deadline": "2999-01-01T00:00:00Z"})
        self.assertEqual(run.run_one(r, m, "http://sim/fin", 5, "Late"), "failed")
        self.assertIn("L3", STORE[r["id"]]["reason"])

    def test_broker_429_and_5xx_are_temporary(self):
        for code in (429, 503):
            STORE.clear(); SENT.clear()
            def _call_err(path, body=None, code=code):
                if path == "/v1/fetch":
                    raise urllib.error.HTTPError(path, code, "busy", {}, io.BytesIO(b'{"detail": "slow down"}'))
                return fake_call(path, body)
            real = run._call; run._call = _call_err
            try:
                send = run._send
                run._send = run.__dict__["_send_real"] if "_send_real" in run.__dict__ else send
                st, msg, _ = _orig_send("http://sim/fin/x", "POST", {}, "k", "FIN_KEY")
                self.assertEqual(st, "unreachable", code)
            finally:
                run._call = real
        r = req("Commit", body={"amount": 1, "kind": "normal"})
        system([("unreachable", "the platform could not complete the call now (503): busy"), (201, {"data": {"id": "C9"}})])
        self.assertEqual(run.run_one(r, M, "http://sim/fin", 5, "Commit"), "done")
        self.assertEqual(len(SENT), 2)

    def test_offset_paging_follows_next_and_keeps_one_copy(self):
        rows = [{"id": i} for i in range(10)]
        def _send(url, method, body, key, secret):
            SENT.append({"url": url, "method": method, "key": key})
            off = int(url.split("offset=")[1].split("&")[0]) if "offset=" in url else 0
            page = rows[off:off + 3]
            if off == 0:
                page = page + page[:1]                                  # the vendor repeats an item
            nxt = off + 3 if off + 3 < len(rows) else None
            return 200, {"Results": page, "Next": nxt, "Count": len(rows)}, False
        run._send = _send
        m = json.loads(json.dumps(M)); m["operations"]["List"]["response"]["max_items"] = 50
        r = req("List")
        self.assertEqual(run.run_one(r, m, "http://sim/fin", 5, "List"), "done")
        got = [x["id"] for x in STORE[r["id"]]["result"]["items"]]
        self.assertEqual(got, list(range(10)))                          # nothing skipped, nothing doubled
        self.assertFalse(STORE[r["id"]]["result"]["truncated"]); self.assertEqual(STORE[r["id"]]["result"]["total"], 10)
        self.assertTrue(all("Idempotency-Key" not in json.dumps(s) for s in SENT))

    def test_truncated_list_says_so(self):
        rows = [{"id": i} for i in range(12)]
        def _send(url, method, body, key, secret):
            off = int(url.split("offset=")[1].split("&")[0]) if "offset=" in url else 0
            return 200, {"Results": rows[off:off + 3], "Next": off + 3 if off + 3 < 12 else None, "Count": 12}, False
        run._send = _send
        r = req("List")
        run.run_one(r, M, "http://sim/fin", 5, "List")
        res = STORE[r["id"]]["result"]
        self.assertEqual((len(res["items"]), res["total"], res["truncated"]), (5, 12, True))

    def test_dot_dot_cannot_be_a_path_value(self):
        for bad in ("..", ".", ""):
            STORE.clear(); SENT.clear()
            r = req("Get", params={"thing_id": bad})
            system([(200, {"id": "x"})])
            self.assertEqual(run.run_one(r, M, "http://sim/fin", 5, "Get"), "rejected", bad)
            self.assertEqual((STORE[r["id"]]["outcome"], len(SENT)), ("invalid", 0))

    def test_unknown_code_and_unreadable_date_are_refused_not_sent(self):
        for body in ({"amount": 1, "kind": "zzz"}, {"amount": 1, "kind": "normal", "on": "12/07/2026"}):
            STORE.clear(); SENT.clear()
            r = req("Commit", body=body)
            system([(201, {"data": {"id": "x"}})])
            self.assertEqual(run.run_one(r, M, "http://sim/fin", 5, "Commit"), "rejected")
            self.assertEqual((STORE[r["id"]]["outcome"], len(SENT)), ("invalid", 0))

    def test_time_zone_is_honoured(self):
        self.assertEqual(run._iso_to("2026-12-07T23:30:00+05:30", "epoch"), run._iso_to("2026-12-07T18:00:00Z", "epoch"))
        self.assertEqual(run._iso_to("2026-12-07", "%d/%m/%Y"), "07/12/2026")

    def test_only_the_mapped_message_is_stored(self):
        oc, msg = run.outcome_of(M, 418, {"weird": "Authorization: Bearer SECRET-VALUE echoed"})
        self.assertNotIn("SECRET-VALUE", msg)
        oc, msg = run.outcome_of(M, 400, {"error": {"code": "X", "detail": "amount too big"}})
        self.assertEqual((oc, msg), ("invalid", "amount too big"))


_orig_send = run._send
if __name__ == "__main__":
    unittest.main(verbosity=1)
