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
sf = cx.file.put(open(os.path.join(HERE, "data", "stp-benchmark-register-2026-11-03.json"), "rb").read())
os.environ.update({"PLANTS_FILE_ID": pf, "REPORT_FILE_ID": rf, "STANDARDS_FILE_ID": sf, "STANDARD_KEY": "dpcc-lab-report-header",
                   "OPERATOR": "Delhi Jal Board",
                   "SITE_KEYS": json.dumps({"Delhi Gate Nalla": "delhi-gate", "Dr. Sen Nursing Home": "sen-nursing-home"})})
for d in ("effluent-standards", "stp-plants", "stp-reports"):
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
S = {o["key"]: o for o in stds}
check("the register: 11 source profiles, 149 limits", len(stds) == 11 and sum(len(o["limits"]) for o in stds) == 149, "%d / %d" % (len(stds), sum(len(o["limits"]) for o in stds)))
check("Schedule VI: all 34 entries for inland surface water", len(S["schedule-vi-inland-surface-water"]["limits"]) == 34)
lim = lambda k, p, lvl=None: [l for l in S[k]["limits"] if l["parameter"] == p and (lvl is None or l["level"] == lvl)]
check("strict comparators kept: MoEFCC 2017 TSS <50 (metro) / <100 (other), FC <1000",
      lim("moefcc-2017-stp-metro", "tss")[0]["comparator"] == "lt" and lim("moefcc-2017-stp-metro", "tss")[0]["max"] == 50
      and lim("moefcc-2017-stp-other", "tss")[0]["max"] == 100 and lim("moefcc-2017-stp-other", "fc")[0]["comparator"] == "lt")
check("DPCC sheet FC is '<230', the 2024 filing '≤230'", lim("dpcc-standards-sheet", "fc")[0]["comparator"] == "lt" and lim("dpcc-filing-2024-04-24", "fc")[0]["comparator"] == "le")
check("NGT 2019: FC desirable 100 and permissible 230; TP 1 only for ponds/lakes",
      lim("ngt-2019-oa-1069-2018", "fc", "desirable")[0]["max"] == 100 and lim("ngt-2019-oa-1069-2018", "fc", "permissible")[0]["max"] == 230
      and lim("ngt-2019-oa-1069-2018", "tp")[0]["condition"] == "Discharge into ponds or lakes")
check("bases kept distinct: DPCC sheet NH4-N and PO4-P; lab header 'ammoniacal nitrogen' and 'as P'",
      lim("dpcc-standards-sheet", "nh3")[0]["basis"] == "NH4-N" and lim("dpcc-standards-sheet", "po4")[0]["basis"] == "PO4-P"
      and lim("dpcc-lab-report-header", "nh3")[0]["basis"] == "ammoniacal nitrogen")
check("not specified is absent, not zero: MoEFCC 2017 has no COD; lab header has no total nitrogen",
      not lim("moefcc-2017-stp-metro", "cod") and not lim("dpcc-lab-report-header", "tn"))
vl=[o for o in store.values() if o.get("schema")=="viz.layer"]
check("the Visualize point layer is written (stp-compliance, joined to the latest reports)",
      len(vl)==1 and vl[0]["geometry"]=="point" and vl[0]["join"]["schema"]=="water.effluent_report" and vl[0]["filters"]=={"plant_type":"STP"})
check("every report references the lab-header profile, which exists",
      all(r.get("standard") == "ds:new-delhi:water/effluent_standard/dpcc-lab-report-header" for r in reps) and "dpcc-lab-report-header" in S)
before = len(store)
for d in ("effluent-standards", "stp-plants", "stp-reports"):
    aos.driver._main = None
    load(os.path.join(ROOT, "drivers", d, "run.py"), d.replace("-", "_") + "_2")
    tok = _current.set(cx)
    try: aos.driver._main()
    finally: _current.reset(tok)
check("re-running writes no new records (idempotent ids)", len(store) == before, "%d -> %d" % (before, len(store)))
try:
    import jsonschema
    defs = {f[:-5]: json.load(open(os.path.join(HERE, "schemas", f))) for f in os.listdir(os.path.join(HERE, "schemas")) if not f.startswith("viz.layer")}
    defs["viz.layer"] = json.load(open(os.path.join(HERE, "schemas", "viz.layer-0.3.0.json")))
    bad = []
    for o in store.values():
        oo = {k: v for k, v in o.items() if not (k == "tenant" and "tenant" not in defs[o["schema"]].get("properties", {}))}
        try: jsonschema.validate(oo, defs[o["schema"]])   # `tenant` is the platform envelope the SDK stamps; the kernel accepts it (live viz.layer records carry it)
        except jsonschema.ValidationError as e: bad.append("%s: %s" % (o["id"], e.message[:90]))
    check("every record validates against its record type definition", not bad, "; ".join(bad[:3]))
except ImportError:
    print("  SKIP schema validation (pip install jsonschema)")
print("ALL PASS" if not fails else "FAILED: %d" % len(fails)); sys.exit(1 if fails else 0)
