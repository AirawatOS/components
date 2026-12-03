#!/usr/bin/env python3
"""record-sync driver (ADR-0161 S2): copy an enterprise system's rows into governed records, by a mapping file.

Config:  MAPPING (a built-in mapping by name, default sis) or MAPPING_JSON (an organisation's own mapping, same shape)
         · SOURCE_URL (overrides the mapping's) ·
         MAX_WRITES_PER_RUN (default 5000).  Secret: SOURCE_API_KEY (the broker injects it; never seen here).
Every source call goes through the broker (/v1/fetch: declared egress, rate limit, audit). A record is written only
when its source row's digest changed, so a quiet run writes nothing. Never deletes: a row gone from the source is
reported, not removed (a later slice decides retention)."""
import hashlib, json, os, sys, time, urllib.error, urllib.parse, urllib.request

API = os.environ.get("AIRAWAT_API", "http://localhost:8080")
TOKEN = os.environ.get("RUN_TOKEN", "")
INJECT = {"name": "SOURCE_API_KEY", "as": "header", "header": "Authorization", "prefix": "Bearer "}
NOW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
PAGE = 200

# Built-in mappings (Studio components are meta.yaml + run.py). An organisation can supply its own with MAPPING_JSON.
#   lookups: tables read once and joined by key · entities: list endpoint → governed type, id template, field rules
#   field rule: "src" | {"names": {locale: src}} | {"from": src, "map": {...}} | {"from": src, "via": lookup, "take": f, "then": {...}}
MAPPINGS = {
    "sis": {
        "system": "sis",
        "source_url": "http://sim-systems:8120/sis",
        "lookups": {
            "programme": {
                "path": "/programmes",
                "key": "programme_id"
            },
            "course": {
                "path": "/courses",
                "key": "course_id"
            },
            "section": {
                "path": "/sections",
                "key": "section_id"
            }
        },
        "entities": [
            {
                "path": "/students",
                "schema": "education.student",
                "key": "student_id",
                "id": "education/student/{student_id}",
                "fields": {
                    "student_id": "student_id",
                    "name": "name_en",
                    "names": {
                        "names": {
                            "en": "name_en",
                            "ar": "name_ar"
                        }
                    },
                    "gender": "gender",
                    "programme_id": "programme_id",
                    "programme": {
                        "from": "programme_id",
                        "via": "programme",
                        "take": "name"
                    },
                    "faculty": {
                        "from": "programme_id",
                        "via": "programme",
                        "take": "faculty"
                    },
                    "level": {
                        "from": "programme_id",
                        "via": "programme",
                        "take": "level"
                    },
                    "year": "year",
                    "status": "status",
                    "gpa": "gpa",
                    "admitted": "admitted"
                }
            },
            {
                "path": "/enrolments",
                "schema": "education.enrolment",
                "key": "enrolment_id",
                "id": "education/enrolment/{enrolment_id}",
                "fields": {
                    "enrolment_id": "enrolment_id",
                    "student_id": "student_id",
                    "section_id": "section_id",
                    "term": "term",
                    "state": "state",
                    "course_id": {
                        "from": "section_id",
                        "via": "section",
                        "take": "course_id"
                    },
                    "course": {
                        "from": "section_id",
                        "via": "section",
                        "take": "course_id",
                        "then": {
                            "via": "course",
                            "take": "title"
                        }
                    }
                }
            },
            {
                "path": "/attendance",
                "schema": "education.attendance",
                "key": "attendance_id",
                "id": "education/attendance/{attendance_id}",
                "fields": {
                    "attendance_id": "attendance_id",
                    "student_id": "student_id",
                    "section_id": "section_id",
                    "term": {
                        "from": "section_id",
                        "via": "section",
                        "take": "term"
                    },
                    "sessions_held": "sessions_held",
                    "sessions_attended": "sessions_attended",
                    "attendance_pct": "attendance_pct",
                    "status": "status"
                }
            },
            {
                "path": "/grades",
                "schema": "education.grade",
                "key": "grade_id",
                "id": "education/grade/{grade_id}",
                "fields": {
                    "grade_id": "grade_id",
                    "student_id": "student_id",
                    "section_id": "section_id",
                    "term": {
                        "from": "section_id",
                        "via": "section",
                        "take": "term"
                    },
                    "mark": "mark",
                    "letter": "letter",
                    "published": "published"
                }
            },
            {
                "path": "/standings",
                "schema": "education.academic_standing",
                "key": "student_id",
                "id": "education/academic_standing/{student_id}",
                "fields": {
                    "student_id": "student_id",
                    "cumulative_gpa": "cumulative_gpa",
                    "standing": "standing",
                    "merit_scholarship_eligible": {
                        "from": "merit_scholarship_eligible",
                        "map": {
                            "yes": True,
                            "no": False
                        }
                    }
                }
            }
        ]
    },
}


def _call(path, body=None):
    req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "X-Run-Token": TOKEN},
                                 method="POST" if body is not None else "GET")
    return json.loads(urllib.request.urlopen(req, timeout=60).read())


def _fetch(url, tries=4):
    """Brokered GET with the source key injected. Retries the source's transient failures (503/504/429)."""
    for attempt in range(tries):
        try:
            r = _call("/v1/fetch", {"url": url, "inject": INJECT})
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < tries - 1:
                time.sleep(min(int(e.headers.get("Retry-After") or 2 ** attempt), 15)); continue
            raise RuntimeError(f"broker refused {url}: {e.code} {e.read()[:200]!r}")
        st = r.get("upstream_status")
        if st in (429, 503, 504) and attempt < tries - 1:
            time.sleep(1 + 2 ** attempt); continue
        if st != 200:
            raise RuntimeError(f"source answered {st} for {url}")
        b = r.get("body")
        return b if isinstance(b, dict) else json.loads(b)
    raise RuntimeError(f"source kept failing for {url}")


def list_all(base, path):
    """Page through a list endpoint (cursor paging). De-duplicates rows a source delivered twice."""
    rows, seen, cursor = [], set(), None
    while True:
        q = {"limit": PAGE, **({"cursor": cursor} if cursor else {})}
        body = _fetch(base + path + "?" + urllib.parse.urlencode(q))
        for r in body.get("items") or []:
            k = json.dumps(r, sort_keys=True)
            if k not in seen:
                seen.add(k); rows.append(r)
        cursor = body.get("next_cursor")
        if not cursor:
            return rows


def map_row(row, fields, lookups):
    out = {}
    for gov, rule in fields.items():
        if isinstance(rule, str):
            v = row.get(rule)
        elif "names" in rule:
            v = {loc: row[src] for loc, src in rule["names"].items() if row.get(src)} or None
        else:
            v = row.get(rule["from"])
            if "map" in rule:
                v = rule["map"].get(str(v), v) if v is not None else None
            step = rule
            while "via" in step and v is not None:
                v = (lookups.get(step["via"], {}).get(str(v)) or {}).get(step["take"])
                step = step.get("then") or {}
        if v is not None:
            out[gov] = v
    return out


def existing_digests(scope):
    have, cursor = {}, None
    while True:
        r = _call("/v1/query", {"scope": scope, "limit": 500, **({"cursor": cursor} if cursor else {})})
        for x in r.get("results") or []:
            o = x.get("object") or x
            have[o.get("id")] = o.get("source_digest")
        cursor = r.get("next_cursor")
        if not cursor:
            return have


def main():
    if os.environ.get("MAPPING_JSON"):
        m = json.loads(os.environ["MAPPING_JSON"])
    else:
        name = os.environ.get("MAPPING") or "sis"
        if name not in MAPPINGS:
            print(f"FAIL: no built-in mapping {name!r} (have {sorted(MAPPINGS)}); or set MAPPING_JSON"); return 2
        m = MAPPINGS[name]
    base = (os.environ.get("SOURCE_URL") or m["source_url"]).rstrip("/")
    cap = int(os.environ.get("MAX_WRITES_PER_RUN") or 5000)
    tenant = os.environ.get("TENANT") or (_call("/v1/context") or {}).get("tenant")
    if not tenant:
        print("FAIL: could not resolve the run tenant (/v1/context)."); return 1
    print(f"record-sync: {m['system']} → {tenant} (from {base})", flush=True)
    lookups = {k: {str(r.get(l["key"])): r for r in list_all(base, l["path"])} for k, l in m.get("lookups", {}).items()}
    written = 0
    for e in m["entities"]:
        rows = list_all(base, e["path"])
        have = existing_digests(e["schema"])
        n_new = n_changed = n_same = 0
        live = set()
        for row in rows:
            rec = map_row(row, e["fields"], lookups)
            rid = f"ds:{tenant}:" + e["id"].format(**row)
            live.add(rid)
            dig = hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:32]
            if have.get(rid) == dig:
                n_same += 1; continue
            if written >= cap:
                continue
            rec.update({"schema": e["schema"], "id": rid, "tenant": tenant, "source_system": m["system"],
                        "synced_at": NOW, "source_digest": dig})
            _call("/v1/write", {"scope": e["schema"], "id": rid, "object": rec, "asserted_at": NOW})
            written += 1
            if rid in have: n_changed += 1
            else: n_new += 1
        gone = len([i for i in have if i and i not in live])
        print(f"  {e['schema']}: {len(rows)} in source · {n_new} new · {n_changed} changed · {n_same} unchanged"
              + (f" · {gone} no longer in the source (kept)" if gone else ""), flush=True)
    if written >= cap:
        print(f"  stopped at MAX_WRITES_PER_RUN={cap}; the next run continues.")
    print(f"done: {written} records written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
