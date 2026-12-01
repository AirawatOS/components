#!/usr/bin/env python3
"""stp-plants — load treatment plant LOCATIONS (STP / WTP / CETP) from a GeoJSON file into `water.treatment_plant`.

Generic: any city's plant layer works. The source is a GeoJSON FeatureCollection of points uploaded to the filestore
(PLANTS_FILE_ID) — e.g. converted from a utility's shapefile. Which property holds the name and the type is config
(NAME_FIELD, TYPE_FIELD); a trailing " - STP" style suffix is stripped from names; SITE_KEYS (JSON {name: key}) maps
names whose report key differs from the plain slug (e.g. "Delhi Gate Nalla" -> "delhi-gate"). No coordinates or names
live in this code. Idempotent: ids are derived from type + key, so a re-run updates the same records.
"""
import os, re, json
from aos import driver, ctx

TYPES = {"STP", "WTP", "CETP"}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def plant_rows(fc, tenant, name_field="plant_name", type_field="plant_type", site_keys=None, operator=None, source=None, now=None):
    """GeoJSON FeatureCollection -> water.treatment_plant rows. Pure (testable)."""
    site_keys = {slug(k): v for k, v in (site_keys or {}).items()}
    rows, seen = [], set()
    for f in (fc or {}).get("features") or []:
        props = f.get("properties") or {}
        geom = f.get("geometry") or {}
        raw_name = str(props.get(name_field) or "").strip()
        ptype = str(props.get(type_field) or "").strip().upper()
        ptype = ptype if ptype in TYPES else "other"
        name = re.sub(r"\s*-\s*(STP|WTP|CETP)\s*$", "", raw_name, flags=re.I).strip()
        if not name:
            continue
        key = site_keys.get(slug(name)) or slug(name)
        oid = "ds:%s:water/treatment_plant/%s-%s" % (tenant, ptype.lower(), key)
        if oid in seen:
            continue
        seen.add(oid)
        loc = None
        if geom.get("type") == "Point" and len(geom.get("coordinates") or []) >= 2:
            lon, lat = geom["coordinates"][:2]
            loc = {"lat": round(float(lat), 6), "lon": round(float(lon), 6)}
        row = {"schema": "water.treatment_plant", "id": oid, "tenant": tenant, "site_key": key, "name": name,
               "plant_type": ptype, "location": loc, "operator": operator or None, "source": source or None,
               "observed_at": now}
        rows.append({k: v for k, v in row.items() if v is not None or k == "location"})
    return rows


@driver.main
def run():
    T = ctx.tenant
    fid = os.environ.get("PLANTS_FILE_ID", "").strip()
    if not T or not fid:
        print("FAIL: need the run tenant and PLANTS_FILE_ID (a GeoJSON FeatureCollection in the filestore)."); return 1
    raw = ctx.file.get(fid)
    if not raw:
        print("FAIL: PLANTS_FILE_ID %s not found in the filestore." % fid); return 1
    fc = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
    rows = plant_rows(fc, T, os.environ.get("NAME_FIELD", "plant_name"), os.environ.get("TYPE_FIELD", "plant_type"),
                      json.loads(os.environ.get("SITE_KEYS") or "{}"), os.environ.get("OPERATOR"),
                      os.environ.get("SOURCE"), ctx.now() if hasattr(ctx, "now") else None)
    if not rows:
        print("FAIL: no plants found in the file (check NAME_FIELD / TYPE_FIELD)."); return 1
    wrote = ctx.write_many(rows) or 0
    by = {}
    for r in rows:
        by[r["plant_type"]] = by.get(r["plant_type"], 0) + 1
    print("[stp-plants] wrote %d water.treatment_plant (%s); %d without a location"
          % (wrote, ", ".join("%s %d" % kv for kv in sorted(by.items())), sum(1 for r in rows if not r.get("location"))))
    return 0


if __name__ == "__main__":
    driver.run()
