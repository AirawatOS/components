#!/usr/bin/env python3
"""stp-reports — load treatment plant EFFLUENT REPORTS into `water.effluent_report` (+ the limits as `water.effluent_standard`).

Input (REPORT_FILE_ID, a JSON file in the filestore) is the STP Monitor's report contract:
  {meta: {period, periodLabel, issuedOn, issuedBy, ...},
   standards: {ph: {min,max}, tss: {max}, ...},
   sites: [{id, name, reports: [{reportNo, serial, samplingDate, tab, phases: [{label, capacityMGD, sampled, status,
                                  remark, inlet, outlet, olms, olmsNote}]}]}]}
The same shape a laboratory's daily API returns later (a fetch driver can replace the file). Generic: no plant, city or
laboratory is named in code. One record per report number (idempotent re-runs). A site with no plant record yet (no
location in the plant layer) gets a plant record WITHOUT a location, so its reports are never orphaned.
The LIMITS are not taken from this file: they come from the benchmark register (driver effluent-standards ->
water.effluent_standard). STANDARD_KEY names the profile the laboratory printed on its reports; each report references
it, and if the limits printed in the file differ from that profile the run says so (it never overwrites the register).
"""
import os, re, json
from aos import driver, ctx

PARAMS = ("ph", "tss", "bod", "cod", "og", "nh3", "po4", "fc")
RANK = {"not_meeting": 2, "other": 1, "meeting": 0}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def _vals(v):
    if not isinstance(v, dict):
        return None
    out = {k: (float(v[k]) if isinstance(v.get(k), (int, float)) else None) for k in PARAMS if k in v}
    return out or None


def _phase(p):
    status = p.get("status") if p.get("status") in RANK else "other"
    return {k: v for k, v in {
        "label": str(p.get("label") or "Plant"), "capacity_mgd": p.get("capacityMGD"),
        "sampled": bool(p.get("sampled", True)), "status": status, "remark": p.get("remark"),
        "inlet": _vals(p.get("inlet")), "outlet": _vals(p.get("outlet")), "olms": _vals(p.get("olms")),
        "olms_note": p.get("olmsNote")}.items() if v is not None or k in ("inlet", "outlet", "olms")}


def printed_vs_register(printed, standard):
    """Compare the limits printed in the report file with the register profile. Returns a list of differences."""
    if not standard:
        return ["the register profile is not loaded yet (run effluent-standards first)"]
    reg = {}
    for l in standard.get("limits") or []:
        reg.setdefault(l["parameter"], l)
    diffs = []
    for k, v in (printed or {}).items():
        r = reg.get(k)
        if r is None:
            diffs.append("%s printed but not in the profile" % k); continue
        for side in ("min", "max"):
            if v.get(side) is not None and r.get(side) is not None and float(v[side]) != float(r[side]):
                diffs.append("%s %s: printed %s, register %s" % (k, side, v[side], r[side]))
    return diffs


def report_rows(doc, tenant, existing_plants=(), standard_key=None, source=None, now=None):
    """The report file -> (plant stub rows, report rows). Pure (testable). Limits are NOT written here."""
    meta = doc.get("meta") or {}
    period = str(meta.get("period") or "")
    if not re.match(r"^\d{4}-\d{2}$", period):
        raise ValueError("meta.period must be YYYY-MM (got %r)" % period)
    issuer = meta.get("issuedBy")
    std_id = "ds:%s:water/effluent_standard/%s" % (tenant, standard_key) if standard_key else None
    have = set(existing_plants)
    stubs, reports = [], []
    for site in doc.get("sites") or []:
        key = slug(site.get("id") or site.get("name"))
        plant_id = "ds:%s:water/treatment_plant/stp-%s" % (tenant, key)
        if plant_id not in have:
            have.add(plant_id)
            stubs.append({"schema": "water.treatment_plant", "id": plant_id, "tenant": tenant, "site_key": key,
                          "name": site.get("name") or key, "plant_type": "STP", "location": None,
                          **({"source": source} if source else {}), **({"observed_at": now} if now else {})})
        for r in site.get("reports") or []:
            phases = [_phase(p) for p in (r.get("phases") or [])]
            if not phases or not r.get("reportNo"):
                continue
            worst = max((p["status"] for p in phases), key=lambda s: RANK[s])
            reports.append({k: v for k, v in {
                "schema": "water.effluent_report", "id": "ds:%s:water/effluent_report/%s" % (tenant, slug(r["reportNo"])),
                "tenant": tenant, "plant": plant_id, "site_key": key, "report_no": r["reportNo"], "serial": r.get("serial"),
                "unit": r.get("tab"), "period": period, "sampling_date": r.get("samplingDate"),
                "issued_on": meta.get("issuedOn"), "issued_by": issuer, "status": worst, "phases": phases,
                "standard": std_id, "source": source, "observed_at": now}.items() if v is not None or k == "unit"})
    return stubs, reports


@driver.main
def run():
    T = ctx.tenant
    fid = os.environ.get("REPORT_FILE_ID", "").strip()
    if not T or not fid:
        print("FAIL: need the run tenant and REPORT_FILE_ID (the report JSON in the filestore)."); return 1
    raw = ctx.file.get(fid)
    if not raw:
        print("FAIL: REPORT_FILE_ID %s not found in the filestore." % fid); return 1
    doc = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
    plants = [(r.get("object") or r).get("id") for r in ctx.facts("water.treatment_plant").list()]
    skey = (os.environ.get("STANDARD_KEY") or "").strip() or None
    stubs, reps = report_rows(doc, T, plants, skey, os.environ.get("SOURCE"), ctx.now() if hasattr(ctx, "now") else None)
    if skey:
        std = next(((r.get("object") or r) for r in ctx.facts("water.effluent_standard").list()
                    if (r.get("object") or r).get("key") == skey), None)
        for d in printed_vs_register(doc.get("standards"), std):
            print("[stp-reports] NOTE limits printed in the report vs register profile %s: %s" % (skey, d))
    w = (ctx.write_many(stubs) or 0 if stubs else 0) + (ctx.write_many(reps) or 0)
    by = {}
    for r in reps:
        by[r["status"]] = by.get(r["status"], 0) + 1
    print("[stp-reports] period %s: %d reports (%s) for %d sites; %d plants without a location added; standard %s; %d written"
          % (doc["meta"]["period"], len(reps), ", ".join("%s %d" % kv for kv in sorted(by.items())),
             len({r["plant"] for r in reps}), len(stubs), skey or "(none)", w))
    return 0


if __name__ == "__main__":
    driver.run()
