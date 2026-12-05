#!/usr/bin/env python3
"""record-sync against the real sim-systems service with a stand-in broker (fetch with key injection, query, write).
Run: SIM_DIR=<path to services/sim-systems> python3 test_record_sync.py"""
import importlib, json, os, socket, sys, tempfile, threading, unittest, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SIM = os.environ.get("SIM_DIR") or os.path.join(HERE, "../../../sim-wt/services/sim-systems")
if not os.path.isfile(os.path.join(SIM, "app.py")):                 # the simulator lives in the airawatos repo
    print("SKIP: sim-systems not found — set SIM_DIR to airawatos/services/sim-systems"); sys.exit(0)
def free():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]
SP, BP = free(), free()
os.environ.update({"DATA_DIR": tempfile.mkdtemp(), "PORT": str(SP), "SIM_KEY_SIS": "k", "SIM_TIMEOUT_S": "0.2"})
sys.path.insert(0, SIM); import app as sim  # noqa
sim.SYSTEMS.update(sim.load_systems()); sim.SYSTEMS["sis"].faults["latency_ms"] = [0, 0]
threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", SP), sim.H).serve_forever, daemon=True).start()

STORE, AUDIT = {}, []
class Broker(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, b): d = json.dumps(b).encode(); self.send_response(200); self.send_header("Content-Length", str(len(d))); self.end_headers(); self.wfile.write(d)
    def do_GET(self): self._send({"tenant": "university-staging"})
    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/fetch":
            inj = b.get("inject") or {}
            AUDIT.append(b["url"])
            url = b["url"].replace("http://sim-systems:8120", "http://127.0.0.1:%d" % SP)
            h = {inj["header"]: inj["prefix"] + "k"} if inj.get("name") == "SOURCE_API_KEY" else {}
            h.update(FAULT)
            try:
                r = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=5); st, body = r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                st, body = e.code, e.read().decode()
            FAULT.clear()
            return self._send({"upstream_status": st, "body": body})
        if self.path == "/v1/write":
            STORE[b["id"]] = b["object"]; return self._send({"ok": True})
        if self.path == "/v1/query":
            rows = sorted((o for o in STORE.values() if o["schema"] == b["scope"]), key=lambda o: o["id"])
            start = int(b.get("cursor") or 0); page = rows[start:start + b["limit"]]
            nxt = str(start + b["limit"]) if start + b["limit"] < len(rows) else None
            return self._send({"results": page, "next_cursor": nxt})
FAULT = {}
threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", BP), Broker).serve_forever, daemon=True).start()
os.environ.update({"AIRAWAT_API": "http://127.0.0.1:%d" % BP, "RUN_TOKEN": "t"})
sys.path.insert(0, HERE); import run  # noqa


class Sync(unittest.TestCase):
    def test_1_first_run_maps_everything(self):
        self.assertEqual(run.main(), 0)
        db = sim.SYSTEMS["sis"].db
        n = lambda s: sum(1 for o in STORE.values() if o["schema"] == s)
        self.assertEqual((n("education.student"), n("education.enrolment"), n("education.grade"), n("education.academic_standing")),
                         (len(db["student"]), len(db["enrolment"]), len(db["grade"]), len(db["standing"])))
        s = STORE["ds:university-staging:education/student/DU260001"]
        self.assertTrue(s["names"]["en"] and s["names"]["ar"] and s["programme"] and s["faculty"])
        e = next(o for o in STORE.values() if o["schema"] == "education.enrolment")
        self.assertTrue(e["course"] and e["course_id"])
        st = STORE["ds:university-staging:education/academic_standing/DU260001"]
        self.assertIsInstance(st["merit_scholarship_eligible"], bool)
        self.assertTrue(all(o["source_system"] == "sis" and o["source_digest"] for o in STORE.values()))

    def test_2_quiet_rerun_writes_nothing_then_a_change_writes_one(self):
        before = dict(STORE); calls = []
        orig = run._call
        def spy(p, b=None):
            if p == "/v1/write": calls.append(b["id"])
            return orig(p, b)
        run._call = spy
        try:
            run.main(); self.assertEqual(calls, [])
            sim.SYSTEMS["sis"].db["student"][0]["status"] = "suspended"
            run.main(); self.assertEqual(calls, ["ds:university-staging:education/student/DU260001"])
            self.assertEqual(STORE[calls[0]]["status"], "suspended")
        finally:
            run._call = orig

    def test_3_transient_source_failure_is_retried(self):
        FAULT["X-Sim-Fault"] = "error"
        run.time.sleep = lambda s: None
        self.assertEqual(run.main(), 0)

    def test_5_organisation_mapping(self):
        os.environ["MAPPING_JSON"] = json.dumps({"system": "sis", "source_url": "http://sim-systems:8120/sis", "lookups": {},
            "entities": [{"path": "/standings", "schema": "education.academic_standing", "key": "student_id",
                          "id": "education/academic_standing/{student_id}", "fields": {"student_id": "student_id", "standing": "standing"}}]})
        try:
            self.assertEqual(run.main(), 0)
        finally:
            del os.environ["MAPPING_JSON"]
        os.environ["MAPPING"] = "nope"
        try:
            self.assertEqual(run.main(), 2)
        finally:
            del os.environ["MAPPING"]

    def test_4_key_goes_through_the_broker_only(self):
        with open(os.path.join(HERE, "run.py")) as fh:
            src = fh.read()
        self.assertNotIn("SOURCE_API_KEY\"]", src); self.assertNotIn("environ[\"SOURCE_API_KEY", src)
        self.assertTrue(all(u.startswith("http://sim-systems:8120/sis/") for u in AUDIT))


if __name__ == "__main__":
    unittest.main(verbosity=1)
