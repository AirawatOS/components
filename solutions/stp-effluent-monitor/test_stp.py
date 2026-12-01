#!/usr/bin/env python3
"""Behavioural check — the STP Effluent Monitor drivers turn the DJB plant layer + the DPCC September 2026 report into
governed records that match the three record type definitions. Runs both REAL drivers against the aos in-memory
registry with the data files in ./data. Exit 1 on failure."""
import os, sys, json, importlib.util
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "_common"))
import aos  # noqa: E402
from aos import Ctx, _current  # noqa: E402

fails = []
def check(name, ok, detail=""):
    print(("  PASS " if ok else "  FAIL ") + name + (" — " + detail if detail else ""))
    if not ok: fails.append(name)

def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m

T = "new-delhi"
store = {}
cx = Ctx.in_memory(store, T)
pf = cx.file.put(open(os.path.join(HERE, "data", "djb-wtp-stp.geojson"), "rb").read())
rf = cx.file.put(open(os.path.join(HERE, "data", "dpcc-stp-2026-09.json"), "rb").read())
os.environ.update({"PLANTS_FILE_ID": pf, "REPORT_FILE_ID": rf, "OPERATOR": "Delhi Jal Board",
                   "SITE_KEYS": json.dumps({"Delhi Gate Nalla": "delhi-gate", "Dr. Sen Nursing Home": "sen-nursing-home"})})
for d in ("stp-plants", "stp-reports"):
    aos.driver._main = None
    m = load(os.path.join(ROOT, "drivers", d, "run.py"), d.replace("-", "_"))
    tok = _current.set(cx)
    try:
        rc = aos.driver._main()
    finally:
        _current.reset(tok)
    check("%s exits 0" % d, rc == 0, str(rc))

by = lambda s: [o for o in store.values() if o.get("schema") == s]
plants, reps, stds = by("water.treatment_plant"), by("water.effluent_report"), by("water.effluent_standard")
stp = [p for p in plants if p["plant_type"] == "STP"]
check("27 plants from the layer + 3 STPs known only from the report", len(plants) == 30 and len(stp) == 21 and
      sum(1 for p in plants if p["location"] is None) == 3, "%d plants, %d STP" % (len(plants), len(stp)))
check("Sonia Vihar exists as a WTP (located) and an STP (no location)",
      {(p["plant_type"], p["location"] is None) for p in plants if p["site_key"] == "sonia-vihar"} == {("WTP", False), ("STP", True)})
check("30 reports, one per DPCC report number", len(reps) == 30 and len({r["report_no"] for r in reps}) == 30)
check("every report joins to an STP plant", all(r["plant"] in {p["id"] for p in stp} for r in reps))
check("site keys from config: Delhi Gate Nalla -> delhi-gate, Dr. Sen Nursing Home -> sen-nursing-home",
      {"delhi-gate", "sen-nursing-home"} <= {p["site_key"] for p in stp if p["location"]})
st = {}
for r in reps: st[r["status"]] = st.get(r["status"], 0) + 1
check("report status = worst phase (7 not meeting incl. Vasant Kunj, 1 other = Molar Band, 22 meeting)", st == {"not_meeting": 7, "other": 1, "meeting": 22}, str(st))
yv = {r["report_no"].rsplit("/", 1)[-1]: r for r in reps if r["site_key"] == "yamuna-vihar"}
check("Yamuna Vihar Phase I and Phase III OLMS as printed in the report (identical)",
      yv["160"]["phases"][0]["olms"] == yv["159"]["phases"][0]["olms"] == {"ph": 7.33, "tss": 27.35, "bod": 18.7, "cod": 80.06, "nh3": 29.07})
ch = [r for r in reps if r["site_key"] == "chilla"][0]["phases"][0]
check("Chilla: meeting (lab sample), OLMS TSS 29.9 kept as reported", ch["status"] == "meeting" and ch["olms"]["tss"] == 29.9)
check("one standard with the eight limits", len(stds) == 1 and set(stds[0]["limits"]) == {"ph", "tss", "bod", "cod", "og", "nh3", "po4", "fc"}
      and stds[0]["limits"]["bod"]["max"] == 10 and stds[0]["limits"]["ph"]["min"] == 6.5)
before = len(store)
for d in ("stp-plants", "stp-reports"):
    aos.driver._main = None
    load(os.path.join(ROOT, "drivers", d, "run.py"), d.replace("-", "_") + "_2")
    tok = _current.set(cx)
    try: aos.driver._main()
    finally: _current.reset(tok)
check("re-running writes no new records (idempotent ids)", len(store) == before, "%d -> %d" % (before, len(store)))
try:
    import jsonschema
    defs = {f[:-5]: json.load(open(os.path.join(HERE, "schemas", f))) for f in os.listdir(os.path.join(HERE, "schemas"))}
    bad = []
    for o in store.values():
        try: jsonschema.validate(o, defs[o["schema"]])
        except jsonschema.ValidationError as e: bad.append("%s: %s" % (o["id"], e.message[:90]))
    check("every record validates against its record type definition", not bad, "; ".join(bad[:3]))
except ImportError:
    print("  SKIP schema validation (pip install jsonschema)")
print("ALL PASS" if not fails else "FAILED: %d" % len(fails)); sys.exit(1 if fails else 0)
