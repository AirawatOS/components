#!/usr/bin/env python3
"""operation-runner driver (ADR-0161 S3): send pending integration.operation_request records to the system of record.

Config:  MAPPING (built-in operations by system, default sis) or MAPPING_JSON (an organisation's own, same shape) ·
         SOURCE_URL (overrides the mapping's) · MAX_PER_RUN (default 50) · MAX_ATTEMPTS (default 5, across runs).
         Secret: SOURCE_API_KEY (the broker injects it; never seen here).
Per request: pending → sent → done | rejected | failed. The Idempotency-Key is the request's own key (default: its id),
so resending a request — after a timeout, a crash between send and record, or a later run — is always safe."""
import json, os, sys, time, urllib.error, urllib.parse, urllib.request

API = os.environ.get("AIRAWAT_API", "http://localhost:8080")
TOKEN = os.environ.get("RUN_TOKEN", "")
INJECT = {"name": "SOURCE_API_KEY", "as": "header", "header": "Authorization", "prefix": "Bearer "}
TEMPORARY = {429, 502, 503, 504}

# Built-in operations. Per operation: method, path (with {param} placeholders), what it changes, how many tries in one
# run. Per system: what each refusal means (status → plain reason); anything not listed is a failure.
MAPPINGS = {
    "sis": {
        "system": "sis",
        "source_url": "http://sim-systems:8120/sis",
        "operations": {
            "RecordAttendance":    {"method": "POST",  "path": "/attendance-marks",          "side_effect": "creates", "tries": 3},
            "RequestGradeChange":  {"method": "POST",  "path": "/grade-change-requests",     "side_effect": "creates", "tries": 3},
            "UpdateStudentStatus": {"method": "PATCH", "path": "/students/{student_id}",     "side_effect": "updates", "tries": 3},
        },
        "refusals": {
            "404": "the system has no such record",
            "409": "not allowed in the record's current state",
            "422": "the system found the request invalid",
        },
    },
}


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _call(path, body=None):
    req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "X-Run-Token": TOKEN},
                                 method="POST" if body is not None else "GET")
    return json.loads(urllib.request.urlopen(req, timeout=150).read())


def _send(url, method, body, key):
    """One brokered call. Returns (status, parsed body or text, replayed). status is an int, or a string when the
    system could not be reached; a refusal by the broker itself is reported as ('broker', reason)."""
    try:
        r = _call("/v1/fetch", {"url": url, "method": method, "body": body, "inject": INJECT,
                                "headers": {"Idempotency-Key": key, "Content-Type": "application/json"}})
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read()).get("detail")
        except Exception:
            d = str(e)
        return "broker", f"the platform refused the call ({e.code}): {d}", False
    st = r.get("upstream_status")
    raw = r.get("body") or ""
    try:
        parsed = json.loads(raw) if raw else {}
    except Exception:
        parsed = raw
    return st, parsed, str((r.get("headers") or {}).get("idempotent-replayed", "")).lower() == "true"


def _save(req, **changes):
    req.update(changes, updated_at=_now())
    _call("/v1/write", {"scope": "integration.operation_request", "id": req["id"], "object": req, "asserted_at": req["updated_at"]})


def pending(system):
    out, cursor = [], None
    for status in ("pending", "sent"):            # "sent" = a previous run stopped between sending and recording
        cursor = None
        while True:
            r = _call("/v1/query", {"scope": "integration.operation_request", "filter": {"status": status, "system": system},
                                    "limit": 200, **({"cursor": cursor} if cursor else {})})
            out += [x.get("object") or x for x in (r.get("results") or [])]
            cursor = r.get("next_cursor")
            if not cursor:
                break
    return sorted(out, key=lambda o: (o.get("requested_at") or "", o.get("id") or ""))


def run_one(req, m, base, max_attempts):
    op = m["operations"].get(req.get("operation") or "")
    if not op:
        _save(req, status="rejected", reason=f"unknown operation {req.get('operation')!r} for {m['system']}",
              completed_at=_now()); return "rejected"
    try:
        path = op["path"].format(**{k: urllib.parse.quote(str(v), safe="") for k, v in (req.get("params") or {}).items()})
    except KeyError as e:
        _save(req, status="rejected", reason=f"missing value for {e.args[0]}", completed_at=_now()); return "rejected"
    key = req.get("idempotency_key") or req["id"]
    attempts = int(req.get("attempts") or 0)
    for i in range(int(op.get("tries", 3))):
        if attempts >= max_attempts:
            break
        attempts += 1
        _save(req, status="sent", attempts=attempts, idempotency_key=key)
        st, out, replayed = _send(base + path, op["method"], req.get("body") or {}, key)
        if isinstance(st, int) and 200 <= st < 300:
            _save(req, status="done", result=out if isinstance(out, dict) else {"text": str(out)[:500]}, replayed=replayed,
                  last_error=None, reason=None, completed_at=_now())
            return "done"
        if st == "broker":
            _save(req, status="failed", last_error=out, reason=out, completed_at=_now()); return "failed"
        msg = (out.get("error") if isinstance(out, dict) else None) or str(out)[:200]
        if str(st) in m.get("refusals", {}):
            _save(req, status="rejected", last_error=f"{st}: {msg}", reason=f"{m['refusals'][str(st)]} — {msg}",
                  completed_at=_now()); return "rejected"
        temporary = (isinstance(st, int) and st in TEMPORARY) or not isinstance(st, int)
        _save(req, status="pending" if temporary else "failed", last_error=f"{st}: {msg}",
              **({} if temporary else {"reason": f"the system answered {st}: {msg}", "completed_at": _now()}))
        if not temporary:
            return "failed"
        time.sleep(min(2 ** i, 8))
    if attempts >= max_attempts:
        _save(req, status="failed", reason=f"gave up after {attempts} attempts — last answer {req.get('last_error')}",
              completed_at=_now()); return "failed"
    return "pending"


def main():
    if os.environ.get("MAPPING_JSON"):
        m = json.loads(os.environ["MAPPING_JSON"])
    else:
        name = os.environ.get("MAPPING") or "sis"
        if name not in MAPPINGS:
            print(f"FAIL: no built-in mapping {name!r} (have {sorted(MAPPINGS)}); or set MAPPING_JSON"); return 2
        m = MAPPINGS[name]
    base = (os.environ.get("SOURCE_URL") or m["source_url"]).rstrip("/")
    cap = int(os.environ.get("MAX_PER_RUN") or 50); max_attempts = int(os.environ.get("MAX_ATTEMPTS") or 5)
    todo = pending(m["system"])[:cap]
    print(f"operation-runner: {m['system']} — {len(todo)} request(s) to send", flush=True)
    counts = {}
    for req in todo:
        try:
            out = run_one(req, m, base, max_attempts)
        except Exception as e:                         # never lose the queue: the request stays for the next run
            print(f"  {req.get('id')}: stopped ({type(e).__name__}: {str(e)[:120]}); it stays queued", flush=True)
            out = "error"
        counts[out] = counts.get(out, 0) + 1
        print(f"  {req.get('operation')} {req.get('id', '').rsplit('/', 1)[-1]}: {out}"
              + (f" — {req.get('reason')}" if out in ("rejected", "failed") and req.get("reason") else "")
              + (" (the system had already applied it)" if out == "done" and req.get("replayed") else ""), flush=True)
    print("done: " + (", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "nothing to send"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
