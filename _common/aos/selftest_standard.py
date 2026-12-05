"""SDK standard step 1 (ADR-0162; 2026-12-05): ctx.query (server filter + every page), ctx.component, Permanent /
Temporary with driver exit codes, fetch headers forwarded, ctx.embed over the broker. Run as a script: exit 0 = pass."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import aos
from aos import Ctx, ctx, Permanent, Temporary, Reject

ok = True
def check(label, cond):
    global ok; print(("  ✓ " if cond else "  ✗ ") + label); ok = ok and cond

# a fake broker: 7 rows of knowledge.ingest_request, 3 per page; honours an equality filter
ROWS = [{"id": "ds:u:knowledge/ingest_request/%d" % i, "schema": "knowledge.ingest_request",
         "status": "pending" if i % 2 else "indexed"} for i in range(7)]
seen = []
def _req(method, path, payload=None, tries=4):
    seen.append((method, path, payload))
    if path == "/v1/query":
        flt = payload.get("filter") or {}
        rows = [r for r in ROWS if all(r.get(k) == v for k, v in flt.items())]
        i = int(payload.get("cursor") or 0); n = 3
        page = [{"id": r["id"], "object": r} for r in rows[i:i + n]]
        return {"results": page, "next_cursor": str(i + n) if i + n < len(rows) else None}
    if path == "/v1/embed":
        return {"model": "bge-m3", "vectors": [[0.1, 0.2] for _ in payload["texts"]]}
    if path == "/v1/complete":
        return {"content": "[]", "model": "kimi-k3", "receipt": "rc-1"}
    if path == "/v1/fetch":
        return {"upstream_status": 201, "body": "{}", "headers": {}}
    return {}

print("[broker query]")
cx = aos._broker_ctx(_req, {})
tok = aos._current.set(cx)
try:
    allr = ctx.query("knowledge.ingest_request")
    check("every page is followed (7 rows, page size 3)", len(allr) == 7)
    pend = ctx.query("knowledge.ingest_request", {"status": "pending"})
    check("the filter is sent to the platform", seen[-1][2].get("filter") == {"status": "pending"})
    check("filtered result is correct (3 pending)", len(pend) == 3 and all(r["status"] == "pending" for r in pend))
    check("rows are the objects, not envelopes", "object" not in pend[0] and pend[0]["schema"] == "knowledge.ingest_request")
    check("a query records the READ scope", "knowledge.ingest_request" in aos.READS)
    print("[broker embed]")
    e = ctx.embed(["a", "b"], kind="doc")
    check("embed calls /v1/embed with texts + kind", seen[-1][1] == "/v1/embed" and seen[-1][2] == {"texts": ["a", "b"], "kind": "doc"})
    check("embed returns the model and one vector per text", e["model"] == "bge-m3" and len(e["vectors"]) == 2)
    print("[broker complete]")
    a = ctx.complete([{"role": "user", "content": "q"}], max_tokens=50)
    check("complete returns the whole answer (model + receipt kept)", a.get("model") == "kimi-k3" and a.get("receipt") == "rc-1")
    print("[broker fetch headers]")
    ctx.fetch("https://sis.example/attendance", method="POST", body="{}", headers={"Idempotency-Key": "op-1"})
    check("headers are sent to the broker (the kernel does not forward them yet)", seen[-1][2].get("headers") == {"Idempotency-Key": "op-1"})
    ctx.fetch("https://sis.example/x")
    check("no headers key when none are given", "headers" not in seen[-1][2])
finally:
    aos._current.reset(tok)

print("[transport: failures are classified, timeouts contained]")
import io, urllib.error, urllib.request
from aos import Permanent as _P, Temporary as _T
_real_urlopen, _real_sleep = urllib.request.urlopen, aos.time.sleep
aos.time.sleep = lambda s: None
calls = []
def _net(plan):
    """plan: path → list of outcomes in order ('timeout' | int HTTP code | dict answer)."""
    def urlopen(req, timeout=None):
        path = req.full_url.split("http://broker", 1)[1]
        calls.append(path)
        o = plan[path].pop(0) if len(plan[path]) > 1 else plan[path][0]
        if o == "timeout":
            raise TimeoutError("timed out")
        if isinstance(o, int):
            raise urllib.error.HTTPError(req.full_url, o, "x", {}, io.BytesIO(b"detail"))
        return io.BytesIO(json.dumps(o).encode())
    return urlopen
import json
os.environ["AIRAWAT_API"] = "http://broker"; os.environ["RUN_TOKEN"] = "t"
def _ctx(plan):
    urllib.request.urlopen = _net(dict({"/v1/context": [{"tenant": "u"}]}, **plan))
    return Ctx.from_broker()
def _raises(fn):
    try:
        fn(); return None
    except Exception as e:
        return type(e)
try:
    cx = _ctx({"/v1/embed": ["timeout"]})
    check("a timeout is retried, then Temporary (not an escaping TimeoutError)", _raises(lambda: cx.embed(["x"])) is _T)
    cx = _ctx({"/v1/embed": ["timeout", {"model": "m", "vectors": [[1]]}]})
    check("a timeout followed by success succeeds", cx.embed(["x"])["model"] == "m")
    cx = _ctx({"/v1/read": [404]})
    check("404 → Permanent", _raises(lambda: cx.get("ds:u:a/b", "a")) is _P)
    cx = _ctx({"/v1/read": [403]})
    r = _raises(lambda: cx.get("ds:u:a/b", "a"))
    check("403 → a plain refusal (Reject, neither Permanent nor Temporary)", r is aos.Reject)
    cx = _ctx({"/v1/read": [503]})
    check("503 after retries → Temporary", _raises(lambda: cx.get("ds:u:a/b", "a")) is _T)
    del calls[:]
    cx = _ctx({"/v1/fetch": [504]})
    _raises(lambda: cx.fetch("https://sis.example/attendance", method="POST", body="{}"))
    check("a POST fetch is sent once — never retried", calls.count("/v1/fetch") == 1)
    del calls[:]
    cx = _ctx({"/v1/fetch": [504]})
    _raises(lambda: cx.fetch("https://sis.example/attendance"))
    check("a GET fetch is retried", calls.count("/v1/fetch") == 4)
    cx = _ctx({"/v1/query": [{"results": [{"id": "ds:u:k/1", "object": {"id": "ds:u:k/1"}}], "next_cursor": "c1"},
                             {"results": [], "next_cursor": None}]})
    check("an empty page after a cursor (kernel lost its place) → Temporary, not a short result",
          _raises(lambda: cx.query("knowledge.chunk", {"doc_id": "a"})) is _T)
    del calls[:]
    cx = _ctx({"/v1/complete": [503]})
    _raises(lambda: cx.complete([{"role": "user", "content": "q"}]))
    check("a model completion is not retried (a retry may bill again)", calls.count("/v1/complete") == 1)
    urllib.request.urlopen = _net({"/v1/context": [503]})
    d = aos._Driver(); d.main(lambda: 0)
    try:
        d.run(); code_ = 0
    except SystemExit as se:
        code_ = se.code
    check("broker down at start → TEMPORARY exit 1 (not a traceback)", code_ == 1)
finally:
    urllib.request.urlopen, aos.time.sleep = _real_urlopen, _real_sleep

print("[in-memory query]")
store = {r["id"]: dict(r) for r in ROWS}
mx = Ctx.in_memory(store, tenant="u")
check("in-memory query filters the same way", len(mx.query("knowledge.ingest_request", {"status": "indexed"})) == 4)

check("in-memory honours the kernel grammar (exists / in)",
      len(mx.query("knowledge.ingest_request", {"missing": {"exists": False}, "status": {"in": ["pending"]}})) == 3)

check("in-memory paths index lists, as the kernel's", len(mx.query("knowledge.ingest_request", {"id": {"prefix": "ds:u:"}})) == 7)
print("[update]")
mx.write({"id": "ds:u:knowledge/document/a", "schema": "knowledge.document", "status": "acquired", "title": "A"})
store["ds:u:knowledge/document/a"]["title"] = "A (renamed meanwhile)"          # another writer changed it
mx.update("ds:u:knowledge/document/a", status="chunked", error=None)
d = store["ds:u:knowledge/document/a"]
check("update changes only the named fields of the latest version", d["status"] == "chunked" and d["title"] == "A (renamed meanwhile)")
nf = False
try:
    mx.update("ds:u:knowledge/document/none", status="x")
except Permanent:
    nf = True
check("update of a missing record is Permanent", nf)
mx.write({"id": "ds:u:governance/rule/r", "schema": "governance.rule", "scope": {"jurisdiction": "national"}})
mx.update("ds:u:governance/rule/r", "governance.rule", scope={"jurisdiction": "state"})
check("a field called 'scope' can be updated", store["ds:u:governance/rule/r"]["scope"] == {"jurisdiction": "state"})
seen_vt = []
_kw = mx._kwrite
mx._kwrite = lambda i, o, valid_time=None, asserted_at=None: (seen_vt.append(valid_time), _kw(i, o))[1]
mx.update("ds:u:governance/rule/r", "governance.rule", valid_from="2026-12-05T00:00:00Z", status="proposed")
check("update carries the time window (stays a bitemporal assertion)", seen_vt[-1] == {"from": "2026-12-05T00:00:00Z"})
mx._kwrite = _kw

print("[component]")
os.environ["AIROS_COMPONENT_ID"] = "ds:airawatdeveloper:engine/doc-chunk-version"; os.environ["AIROS_COMPONENT_VERSION"] = "0.2.0"
check("ctx.component comes from the platform", mx.component.id.endswith("doc-chunk-version") and mx.component.version == "0.2.0")
check("provenance() carries id + version", mx.component.provenance(run="r1") == {"component": "ds:airawatdeveloper:engine/doc-chunk-version", "version": "0.2.0", "run": "r1"})

print("[driver exit codes]")
check("Permanent and Temporary are Rejects", issubclass(Permanent, Reject) and issubclass(Temporary, Reject))
orig = Ctx.from_broker
Ctx.from_broker = classmethod(lambda cls, body=None: Ctx.in_memory({}, tenant="u"))
def code(exc):
    d = aos._Driver(); d.main(lambda: (_ for _ in ()).throw(exc))
    try:
        d.run(); return 0
    except SystemExit as se:
        return se.code
try:
    check("Permanent → exit 2", code(Permanent("no text")) == 2)
    check("Temporary → exit 1", code(Temporary("busy")) == 1)
finally:
    Ctx.from_broker = orig

print("RESULT:", "ALL PASS" if ok else "FAIL"); sys.exit(0 if ok else 1)
