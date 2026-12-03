#!/usr/bin/env python3
"""operation-runner against the real sim-systems service with a stand-in broker that applies the K-op rule (a write to
a declared write host needs an Idempotency-Key), forwards the allowed headers and returns `idempotent-replayed`.
The broker can also LOSE the system's answer after the system applied it — the case idempotency keys exist for.
Run: SIM_DIR=<path to services/sim-systems> python3 test_operation_runner.py"""
import json, os, socket, sys, tempfile, threading, unittest, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SIM = os.environ.get("SIM_DIR") or os.path.join(HERE, "../../../sim-wt/services/sim-systems")
def free():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]
SP, BP = free(), free()
os.environ.update({"DATA_DIR": tempfile.mkdtemp(), "PORT": str(SP), "SIM_KEY_SIS": "k", "SIM_TIMEOUT_S": "0.2"})
sys.path.insert(0, SIM); import app as sim  # noqa
sim.SYSTEMS.update(sim.load_systems()); sim.SYSTEMS["sis"].faults["latency_ms"] = [0, 0]
threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", SP), sim.H).serve_forever, daemon=True).start()

STORE, MODE = {}, {"lose_answer": 0, "fault": None, "fault_times": 0}
class Broker(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, b):
        d = json.dumps(b).encode(); self.send_response(code); self.send_header("Content-Length", str(len(d))); self.end_headers(); self.wfile.write(d)
    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/fetch":
            m = (b.get("method") or "GET").upper(); h = b.get("headers") or {}
            if m != "GET" and not h.get("Idempotency-Key"):
                return self._send(428, {"detail": "a write must carry an Idempotency-Key"})
            fw = {"Authorization": "Bearer k", **{k: v for k, v in h.items() if k in ("Idempotency-Key", "If-Match", "Content-Type")}}
            if MODE["fault"] and MODE["fault_times"] > 0:
                fw["X-Sim-Fault"] = MODE["fault"]; MODE["fault_times"] -= 1
            url = b["url"].replace("http://sim-systems:8120", "http://127.0.0.1:%d" % SP)
            req = urllib.request.Request(url, method=m, headers=fw, data=json.dumps(b.get("body") or {}).encode() if m != "GET" else None)
            try:
                r = urllib.request.urlopen(req, timeout=5); st, body, hd = r.status, r.read().decode(), r.headers
            except urllib.error.HTTPError as e:
                st, body, hd = e.code, e.read().decode(), e.headers
            if MODE["lose_answer"] > 0:                       # the system DID apply it; the answer never arrives
                MODE["lose_answer"] -= 1
                return self._send(200, {"upstream_status": 504, "body": "", "headers": {}})
            return self._send(200, {"upstream_status": st, "body": body,
                                    "headers": {k.lower(): v for k, v in hd.items() if k.lower() in ("idempotent-replayed", "etag", "location")}})
        if self.path == "/v1/write":
            STORE[b["id"]] = json.loads(json.dumps(b["object"])); return self._send(200, {"ok": True})
        if self.path == "/v1/query":
            f = b.get("filter") or {}
            rows = [o for o in STORE.values() if o["schema"] == b["scope"] and all(o.get(k) == v for k, v in f.items())]
            return self._send(200, {"results": [{"object": o} for o in sorted(rows, key=lambda o: o["id"])], "next_cursor": None})
threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", BP), Broker).serve_forever, daemon=True).start()
os.environ.update({"AIRAWAT_API": "http://127.0.0.1:%d" % BP, "RUN_TOKEN": "t", "MAX_ATTEMPTS": "4"})
sys.path.insert(0, HERE); import run  # noqa
run.time.sleep = lambda s: None
DB = sim.SYSTEMS["sis"].db
N = [0]
def ask(op, params=None, body=None, **extra):
    N[0] += 1; rid = "ds:uni:integration/operation_request/r%03d" % N[0]
    STORE[rid] = dict({"schema": "integration.operation_request", "id": rid, "system": "sis", "operation": op, "params": params or {},
                       "body": body or {}, "status": "pending", "requested_at": "2026-12-04T00:00:%02dZ" % N[0]}, **extra)
    return rid


class Runner(unittest.TestCase):
    def test_1_attendance_done_and_resend_is_replayed(self):
        mark = {"section_id": "SEC-003", "session_date": "2026-12-04", "student_id": "DU260003", "present": True}
        a = ask("RecordAttendance", body=mark)
        run.main()
        self.assertEqual(STORE[a]["status"], "done"); self.assertFalse(STORE[a]["replayed"])
        n = len(DB["attendance_mark"])
        STORE[a]["status"] = "sent"                       # as if a run stopped after sending, before recording
        run.main()
        self.assertEqual((STORE[a]["status"], STORE[a]["replayed"], len(DB["attendance_mark"])), ("done", True, n))

    def test_2_lost_answer_is_retried_and_applied_once(self):
        before = len(DB["grade_change_request"])
        g = ask("RequestGradeChange", body={"student_id": "DU260004", "section_id": "SEC-004", "requested_mark": 70, "reason": "re-marking"})
        MODE["lose_answer"] = 1
        run.main()
        self.assertEqual((STORE[g]["status"], STORE[g]["replayed"], STORE[g]["attempts"]), ("done", True, 2))
        self.assertEqual(len(DB["grade_change_request"]), before + 1)      # applied exactly once

    def test_3_refusal_is_rejected_with_reason_not_retried(self):
        sid = next(s["student_id"] for s in DB["student"] if s["status"] == "active")
        s1 = ask("UpdateStudentStatus", params={"student_id": sid}, body={"status": "suspended"})
        s2 = ask("UpdateStudentStatus", params={"student_id": sid}, body={"status": "graduated"})
        run.main()
        self.assertEqual(STORE[s1]["status"], "done")
        self.assertEqual((STORE[s2]["status"], STORE[s2]["attempts"]), ("rejected", 1))
        self.assertIn("not allowed in the record's current state", STORE[s2]["reason"])

    def test_4_busy_system_retried_then_given_up(self):
        b = ask("RecordAttendance", body={"section_id": "SEC-005", "session_date": "2026-12-04", "student_id": "DU260005", "present": False})
        MODE.update(fault="error", fault_times=2)
        run.main()                                         # 2 busy answers, then success within the same run
        self.assertEqual((STORE[b]["status"], STORE[b]["attempts"]), ("done", 3))
        c = ask("RecordAttendance", body={"section_id": "SEC-006", "session_date": "2026-12-04", "student_id": "DU260006", "present": True})
        MODE.update(fault="error", fault_times=99)
        run.main(); self.assertEqual((STORE[c]["status"], STORE[c]["attempts"]), ("pending", 3))   # stays queued
        run.main(); self.assertEqual((STORE[c]["status"], STORE[c]["attempts"]), ("failed", 4))    # MAX_ATTEMPTS reached
        self.assertIn("gave up after 4 attempts", STORE[c]["reason"])
        MODE.update(fault=None, fault_times=0)

    def test_5_bad_requests_rejected_without_calling(self):
        u = ask("DeleteEverything"); p = ask("UpdateStudentStatus", body={"status": "active"})
        run.main()
        self.assertEqual((STORE[u]["status"], STORE[p]["status"]), ("rejected", "rejected"))
        self.assertIn("unknown operation", STORE[u]["reason"]); self.assertIn("student_id", STORE[p]["reason"])

    def test_6_invalid_body_rejected(self):
        x = ask("RecordAttendance", body={"section_id": "SEC-001"})
        run.main()
        self.assertEqual(STORE[x]["status"], "rejected"); self.assertIn("invalid", STORE[x]["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
