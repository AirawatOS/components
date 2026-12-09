#!/usr/bin/env python3
"""operation-runner driver (ADR-0161 S3/S4/S5): perform requested business operations on an organisation's systems of
record. Apps, services and workflows create an integration.operation_request; this driver sends it through the
broker's governed egress (the system's key is injected by the broker, never seen here) and records the outcome.

Config:  MAPPING (built-in, default sis) or MAPPING_JSON — the organisation's own: ONE system mapping, or
         {"systems": [mapping, …]} for several · SOURCE_URL (overrides a single mapping's) · MAX_PER_RUN (default 50) ·
         MAX_ATTEMPTS (default 5, across runs). Secrets: one per system (mapping "secret", default SOURCE_API_KEY).

0.2.0 (S4): a request names EITHER a catalogue operation (education.record_attendance — the organisation's
integration.binding picks the system + system operation, the catalogue's required fields are checked first) OR a
system operation directly (system sis, RecordAttendance).

0.3.0 (S5 — "replace the simulator with the real system without code changes"): everything system-specific is
configuration in the mapping —
  - request translation   operations.<op>.request {vendor.path: spec}, path_params, query  (catalogue → vendor)
  - response translation  operations.<op>.response {item | items, fields {catalogue_field: spec}, all_pages}
  - paging                mapping.paging {style cursor|page|offset, …}  (reads that span pages)
  - error translation     mapping.errors {code, message, outcomes {vendor code: outcome}, by_status}
                          → one of five outcomes: invalid · not_permitted · not_found · conflict · retry_later
                          (only retry_later is retried; the rest are rejected with the system's reason)
  - late completion       operations.<op>.completion {when_status, reference, poll, field, done, failed, reason,
                          every_s, max_s}: an accepted-now-finished-later write waits (status "waiting") and is
                          polled on later runs until done, refused or out of time
A spec: "$body.x" | "$params.x" | "$request.x" (request side) · "vendor.path" (response side) · {"const": v} ·
{"from": …, "codes": {…}, "date": "%d/%m/%Y"|"epoch", "scale": n, "round": n, "default": v} · {"compare": [a, op, b]}.
Per request: pending → sent → done | waiting → done | rejected | failed. The Idempotency-Key is the request's own key
(default: its id), so resending a request — after a timeout, a crash between send and record, a later run — is safe."""
import json, os, sys, time, urllib.error, urllib.parse, urllib.request

API = os.environ.get("AIRAWAT_API", "http://localhost:8080")
TOKEN = os.environ.get("RUN_TOKEN", "")
TEMPORARY = {429, 500, 502, 503, 504}
COMPONENT = "ds:airawatdeveloper:driver/operation-runner"
PLATFORM = "ds:airawat:"                       # the catalogue is the platform steward's; an organisation cannot shadow it
OUTCOMES = ("invalid", "not_permitted", "not_found", "conflict", "retry_later")
_BY_STATUS = {400: "invalid", 422: "invalid", 428: "invalid", 401: "not_permitted", 403: "not_permitted",
              404: "not_found", 409: "conflict", 412: "conflict"}
_PLAIN = {"invalid": "the system found the request invalid", "not_permitted": "the system did not allow this client to do it",
          "not_found": "the system has no such record", "conflict": "not allowed in the record's current state",
          "retry_later": "the system is temporarily unavailable"}

# Built-in operations (kept for 0.2.0 installs). Anything system-specific belongs in the organisation's MAPPING_JSON.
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


def _now(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t if t is not None else time.time()))


def _call(path, body=None):
    req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "X-Run-Token": TOKEN},
                                 method="POST" if body is not None else "GET")
    return json.loads(urllib.request.urlopen(req, timeout=150).read())


# ---- translation (generic; every vendor detail comes from the mapping) ------------------------------------------
def _get(obj, path):
    """A dotted path into a dict ("data.requestNo", "items.0.id"); None when absent."""
    for p in str(path).split("."):
        if isinstance(obj, dict):
            obj = obj.get(p)
        elif isinstance(obj, list) and p.isdigit() and int(p) < len(obj):
            obj = obj[int(p)]
        else:
            return None
    return obj


def _put(obj, path, value):
    parts = str(path).split(".")
    for p in parts[:-1]:
        obj = obj.setdefault(p, {})
    obj[parts[-1]] = value


class Untranslatable(ValueError):
    """The request cannot be said faithfully in the system's terms (an unknown code, an unreadable date) — it is
    refused as `invalid` instead of being sent as-is."""


def _iso_to(v, fmt):
    """catalogue date/time (ISO 8601; an offset or Z is honoured, converted to UTC) → the vendor's format."""
    import datetime as _dt
    s = str(v).strip()
    try:
        d = _dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if "T" in s else _dt.datetime.strptime(s[:10], "%Y-%m-%d")
    except ValueError:
        raise Untranslatable("not an ISO date/time: %r" % (v,))
    if d.tzinfo is not None:
        d = d.astimezone(_dt.timezone.utc).replace(tzinfo=None)
    if fmt == "epoch":
        import calendar
        return calendar.timegm(d.timetuple())
    return d.strftime(fmt)


def _to_iso(v, fmt):
    """the vendor's date/time → catalogue ISO (a date stays a date)."""
    if v in (None, ""):
        return v
    try:
        if fmt == "epoch":
            return _now(int(float(v)))
        t = time.strptime(str(v), fmt)
    except (ValueError, TypeError, OverflowError, OSError):   # 1e20 / inf / NaN / garbage: keep the vendor's value
        return v
    return time.strftime("%Y-%m-%dT%H:%M:%SZ" if any(x in fmt for x in ("%H", "%M")) else "%Y-%m-%d", t)


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _val(spec, ctx, side):
    """Evaluate one mapping spec. side = "request" (catalogue → vendor; "$…" refers to the request) or
    "response" (vendor → catalogue; a bare string is a path into the vendor's record)."""
    if isinstance(spec, str):
        if spec.startswith("$"):
            src, _, path = spec[1:].partition(".")
            return _get(ctx.get(src), path) if path else ctx.get(src)
        return _get(ctx.get("item"), spec) if side == "response" else spec
    if not isinstance(spec, dict):
        return spec
    if "const" in spec:
        return spec["const"]
    if "compare" in spec:
        a, op, b = spec["compare"]
        a, b = _num(_val(a, ctx, side)), _num(_val(b, ctx, side))
        if a is None or b is None:
            return None
        return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b, "==": a == b, "!=": a != b}[op]
    v = _val(spec.get("from"), ctx, side)
    if v in (None, "") and "default" in spec:
        return spec["default"]
    if "codes" in spec and v is not None:
        if str(v) in spec["codes"]:
            v = spec["codes"][str(v)]
        elif "*" in spec["codes"]:
            v = spec["codes"]["*"]
        elif side == "request":                              # never send a value the system's codes do not know
            raise Untranslatable("%r is not one of %s" % (v, ", ".join(sorted(spec["codes"]))))
    if spec.get("date") and v not in (None, ""):
        v = _iso_to(v, spec["date"]) if side == "request" else _to_iso(v, spec["date"])
    if spec.get("scale") is not None and _num(v) is not None:
        v = _num(v) * spec["scale"]
    if spec.get("round") is not None and _num(v) is not None and _num(v) == _num(v) and abs(_num(v)) != float("inf"):
        v = round(_num(v), spec["round"]) if spec["round"] else int(round(_num(v)))
    elif spec.get("scale") is not None and isinstance(v, float) and v.is_integer():
        v = int(v)
    if spec.get("type") == "string" and v is not None:
        v = str(v)
    return v


def _seg(v):
    """One URL path segment: percent-encoded, and never empty, '.' or '..' (it would step to another endpoint)."""
    t = str(v)
    if t.strip() in ("", ".", ".."):
        raise Untranslatable("%r cannot be used as a path value" % (t,))
    return urllib.parse.quote(t, safe="")


def build_request(op, req):
    """(path, body, query) for the vendor, from the catalogue-shaped request. Without request/path_params/query
    the request's body and params go unchanged (0.2.0 behaviour)."""
    ctx = {"body": req.get("body") or {}, "params": req.get("params") or {}, "request": req}
    if op.get("path_params"):
        pv = {k: _val(s, ctx, "request") for k, s in op["path_params"].items()}
    else:
        pv = dict(ctx["params"])
    path = op["path"].format(**{k: _seg(v) for k, v in pv.items() if v is not None})
    if op.get("request"):
        body = {}
        for vpath, spec in op["request"].items():
            v = _val(spec, ctx, "request")
            if v is not None:
                _put(body, vpath, v)
    else:
        body = ctx["body"]
    q = {k: _val(s, ctx, "request") for k, s in (op.get("query") or {}).items()}
    q = {k: v for k, v in q.items() if v not in (None, "")}
    return path, body, q


def map_response(op, raw, req):
    """The vendor's answer → the catalogue's shape (op.response), or the raw answer when none is configured."""
    r = op.get("response")
    if isinstance(raw, list) and r and r.get("items") in ("", "."):   # a vendor that answers with a bare JSON array
        raw = {"__items__": raw}
    if not r or not isinstance(raw, dict):
        return raw if isinstance(raw, dict) else {"text": str(raw)[:500]}
    ctx = {"raw": raw, "request": req, "body": req.get("body") or {}, "params": req.get("params") or {}}

    def one(rec):
        if not r.get("fields"):
            return rec
        c = dict(ctx, item=rec)
        return {f: _val(s, c, "response") for f, s in r["fields"].items()}
    if "items" in r:
        items = raw.get("__items__") if r["items"] in ("", ".") else _get(raw, r["items"])
        out = {"items": [one(x) for x in (items or []) if isinstance(x, dict)]}
        for k in ("total", "truncated"):                     # set by fetch_all: never a silent cut
            if raw.get("__%s__" % k) is not None:
                out[k] = raw["__%s__" % k]
        return out
    rec = _get(raw, r["item"]) if r.get("item") else raw
    return one(rec if isinstance(rec, dict) else {})


def outcome_of(m, st, out):
    """(outcome, the system's message) for a non-2xx answer, from the mapping's error translation."""
    ef = m.get("errors") or {}
    msg = None
    if isinstance(out, dict):
        msg = _get(out, ef["message"]) if ef.get("message") else None
        msg = msg or out.get("error") if not isinstance(out.get("error"), dict) else msg
        code = _get(out, ef["code"]) if ef.get("code") else None
        if code is not None and str(code) in (ef.get("outcomes") or {}):
            return ef["outcomes"][str(code)], str(msg or code)
    msg = str(msg or ("the system answered %s" % st))      # only the mapped message — never the raw vendor body
    if isinstance(st, int):
        oc = (ef.get("by_status") or {}).get(str(st))
        if oc:
            return oc, msg
        if st in TEMPORARY or st >= 500:
            return "retry_later", msg
        return _BY_STATUS.get(st, "invalid"), msg
    return "retry_later", msg                                    # unreachable / no answer


# ---- the broker -------------------------------------------------------------------------------------------------
def _send(url, method, body, key, secret):
    """One brokered call. Returns (status, parsed body or text, replayed). status is an int, or a string when the
    system could not be reached; a refusal by the broker itself is reported as ('broker', reason)."""
    inject = {"name": secret, "as": "header", "header": "Authorization", "prefix": "Bearer "}
    try:
        hdr = {"Content-Type": "application/json", **({"Idempotency-Key": key} if method != "GET" else {})}
        r = _call("/v1/fetch", {"url": url, "method": method, "body": body if method != "GET" else None, "inject": inject,
                                "headers": hdr})
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read()).get("detail")
        except Exception:
            d = str(e)
        if e.code == 429 or e.code >= 500:                   # busy / unreachable: the system may or may not have it
            return "unreachable", f"the platform could not complete the call now ({e.code}): {d}", False
        return "broker", f"the platform refused the call ({e.code}): {d}", False
    st = r.get("upstream_status")
    raw = r.get("body") or ""
    try:
        parsed = json.loads(raw) if raw else {}
    except Exception:
        parsed = raw
    return st, parsed, str((r.get("headers") or {}).get("idempotent-replayed", "")).lower() == "true"


def fetch_all(m, op, base, path, q, key, secret):
    """A read: one page, or every page up to response.max_items when response.all_pages (the mapping's paging)."""
    r = op.get("response") or {}
    pg = m.get("paging") or {}
    style, items, total, st, out, replayed = pg.get("style"), [], None, None, None, False
    q = dict(q)
    if r.get("all_pages") and pg.get("limit_param"):
        q.setdefault(pg["limit_param"], pg.get("page_size", 100))
    page, offset, cursor, seen = 1, 0, None, set()
    while True:
        qq = dict(q)
        if r.get("all_pages"):
            if style == "page":
                qq[pg.get("page_param", "page")] = page
            elif style == "offset":
                qq[pg.get("offset_param", "offset")] = offset
            elif cursor:
                qq[pg.get("cursor_param", "cursor")] = cursor
        url = base + path + ("?" + urllib.parse.urlencode(qq) if qq else "")
        st, out, replayed = _send(url, "GET", None, key, secret)
        if not (isinstance(st, int) and 200 <= st < 300) or not r.get("all_pages") or "items" not in r:
            return st, out, replayed
        got = (out if isinstance(out, list) else None) if r["items"] in ("", ".") else _get(out, r["items"])
        got = got or []
        for x in got:                                        # a repeated item (a vendor's duplicate) is kept once
            sig = json.dumps(x, sort_keys=True, default=str)
            if sig not in seen:
                seen.add(sig); items.append(x)
        total = _get(out, pg["total"]) if pg.get("total") else total
        if not got or len(items) >= int(r.get("max_items", 500)):
            break
        if style == "page":
            pages = _get(out, pg["pages"]) if pg.get("pages") else None
            if pages is not None and page >= int(pages):
                break
            page += 1
        elif style == "offset":
            nxt = _get(out, pg["next"]) if pg.get("next") else None
            if pg.get("next"):                               # the vendor says where the next page starts
                if nxt in (None, "") or _num(nxt) is None or int(_num(nxt)) <= offset:
                    break
                offset = int(_num(nxt))
            else:
                offset += len(got)
            if total is not None and offset >= int(total):
                break
        else:
            cursor = _get(out, pg["next"]) if pg.get("next") else None
            if not cursor:
                break
    cap = int(r.get("max_items", 500))
    merged = json.loads(json.dumps(out)) if isinstance(out, dict) else {}
    if r["items"] in ("", "."):
        merged = {"__items__": items[:cap]}
    else:
        _put(merged, r["items"], items[:cap])
    merged["__total__"] = int(total) if _num(total) is not None else len(items)
    merged["__truncated__"] = len(items) > cap or (total is not None and _num(total) is not None and int(total) > min(len(items), cap))
    return st, merged, replayed


# ---- records ----------------------------------------------------------------------------------------------------
def _save(req, **changes):
    req.update(changes, updated_at=_now())
    _call("/v1/write", {"scope": "integration.operation_request", "id": req["id"], "object": req, "asserted_at": req["updated_at"]})


def _all(scope, flt=None):
    out, cursor = [], None
    while True:
        r = _call("/v1/query", {"scope": scope, "limit": 200, **({"filter": flt} if flt else {}), **({"cursor": cursor} if cursor else {})})
        out += [x.get("object") or x for x in (r.get("results") or [])]
        cursor = r.get("next_cursor")
        if not cursor:
            return out


def catalogue():
    """The platform's operation catalogue (only the platform steward's entries count)."""
    return {o["name"]: o for o in _all("integration.operation")
            if str(o.get("id", "")).startswith(PLATFORM) and o.get("name") and o.get("status", "active") == "active"}


def bindings(tenant):
    """This organisation's active bindings: operation → binding (only its own records count)."""
    return {b["operation"]: b for b in _all("integration.binding")
            if str(b.get("id", "")).startswith("ds:%s:" % tenant) and b.get("operation") and b.get("status", "active") == "active"}


def pending():
    out = []
    for status in ("pending", "sent", "waiting"):  # "sent" = a previous run stopped between sending and recording
        out += _all("integration.operation_request", {"status": status})
    now = _now()
    out = [o for o in out if o.get("status") != "waiting" or ((o.get("wait") or {}).get("next_check_at") or "") <= now]
    return sorted(out, key=lambda o: (o.get("requested_at") or "", o.get("id") or ""))


def route(req, maps, cat, binds):
    """(mapping, system operation, binding id) for this request, ("reject", reason), or None when it belongs to a
    system or runner this install does not serve."""
    name = req.get("operation") or ""
    if name in cat:                                            # a catalogue operation (S4)
        b = binds.get(name)
        if not b:
            return "reject", "this organisation has not connected %s to a system" % name
        if (b.get("component") and b["component"] != COMPONENT) or b.get("system") not in maps:
            return None                                        # bound to another system or runner — not ours
        c = cat[name]; body = req.get("body") or {}; params = req.get("params") or {}
        miss = [f["name"] for f in c.get("required_fields") or [] if body.get(f["name"]) in (None, "")]
        miss += [p for p in c.get("params") or [] if params.get(p) in (None, "")]
        if miss:
            return "reject", "missing " + ", ".join(miss) + " (required by %s)" % name
        return maps[b["system"]], b.get("system_operation") or "", b.get("id")
    if req.get("system") in maps:                              # a system operation named directly (S3)
        return maps[req["system"]], name, None
    if cat and not req.get("system"):                          # 0.4.2: nobody can ever serve it — say so, don't wait forever
        return "reject", "%s is not in the platform's operation catalogue (and the request names no system)" % (name or "(no operation)")
    return None                                                # another system's request — not ours


def _reject(req, oc, msg, m, st):
    plain = (m.get("refusals") or {}).get(str(st)) or _PLAIN.get(oc, "the system refused the request")
    _save(req, status="rejected", outcome=oc, last_error=f"{st}: {msg}", reason=f"{plain} — {msg}", completed_at=_now())
    return "rejected"


def _start_wait(req, op, out, result):
    c = op["completion"]
    ref = _get(out, c["reference"]) if c.get("reference") else None
    now = time.time()
    _save(req, status="waiting", result=result, last_error=None, reason=None,
          wait={"reference": None if ref is None else str(ref), "checks": 0,
                "next_check_at": _now(now + int(c.get("every_s", 60))),
                "deadline": _now(now + int(c.get("max_s", 3600)))})
    return "waiting"


def _is_waiting(op, st, out):
    c = op.get("completion")
    if not c:
        return False
    if st in (c.get("when_status") or []):
        return True
    if c.get("field") and c.get("pending"):
        return str(_get(out, c["field"])) in [str(x) for x in c["pending"]]
    return False


def poll_one(req, m, op, base, secret):
    """A waiting request: ask the system how it ended (completion.poll), on the schedule the mapping gives. Past the
    deadline it still asks ONCE more first — a system that finished just before then is never recorded as failed."""
    c = op.get("completion")
    w = dict(req.get("wait") or {})
    if not c or not (c.get("poll") or {}).get("path"):
        _save(req, status="failed", reason="the mapping no longer says how to check this system's late answer "
              "(completion.poll); reference %s — check it in the system" % w.get("reference"), completed_at=_now())
        return "failed"
    try:
        path = c["poll"]["path"].format(ref=_seg(w.get("reference") or ""),
                                        **{k: _seg(v) for k, v in (req.get("params") or {}).items() if v is not None})
    except (Untranslatable, KeyError) as e:
        _save(req, status="failed", reason="cannot check the late answer (%s); reference %s" % (e, w.get("reference")),
              completed_at=_now())
        return "failed"
    st, out, _ = _send(base + path, c["poll"].get("method", "GET"), None, req.get("idempotency_key") or req["id"], secret)
    w["checks"] = int(w.get("checks") or 0) + 1
    if isinstance(st, int) and 200 <= st < 300:
        state = str(_get(out, c["field"]))
        if state in [str(x) for x in c.get("done") or []]:
            _save(req, status="done", result=_safe_result(dict(op, response=c.get("response") or op.get("response")), out, req),
                  wait=w, outcome=None, completed_at=_now())
            return "done"
        if state in [str(x) for x in c.get("failed") or []]:
            why = (_get(out, c["reason"]) if c.get("reason") else None) or state
            _save(req, status="rejected", outcome="conflict", wait=w, reason=f"the system did not complete it — {why}",
                  completed_at=_now())
            return "rejected"
    if _now() > (w.get("deadline") or ""):                   # asked once more past the deadline — still not finished
        _save(req, status="failed", wait=w, completed_at=_now(),
              reason=("not confirmed: the system accepted it but had not finished after %s s — reference %s; check it "
                      "in the system before asking again" % (c.get("max_s", 3600), w.get("reference"))))
        return "failed"
    w["next_check_at"] = _now(time.time() + int(c.get("every_s", 60)))
    _save(req, wait=w, last_error=None if isinstance(st, int) and st < 300 else f"poll {st}")
    return "waiting"


def _safe_result(op, out, req):
    """The answer in catalogue terms — and if the vendor's answer cannot be translated, the request is still DONE
    (the system did it): the result says what could not be read instead of the request failing and being resent."""
    try:
        return map_response(op, out, req)
    except Exception as e:                                   # a broken vendor value must never turn an applied write
        return {"mapping_error": "%s: %s" % (type(e).__name__, str(e)[:160])}   # into failed / resent


def run_one(req, m, base, max_attempts, sysop):
    op = m["operations"].get(sysop)
    if not op:
        _save(req, status="rejected", reason=f"unknown operation {sysop!r} for {m['system']}", completed_at=_now())
        return "rejected"
    secret = m.get("secret") or "SOURCE_API_KEY"
    if req.get("status") == "waiting":
        return poll_one(req, m, op, base, secret)
    try:
        path, body, q = build_request(op, req)
    except KeyError as e:
        _save(req, status="rejected", outcome="invalid", reason=f"missing value for {e.args[0]}", completed_at=_now())
        return "rejected"
    except Untranslatable as e:
        _save(req, status="rejected", outcome="invalid", reason=f"cannot be said in the system's terms: {e}", completed_at=_now())
        return "rejected"
    key = req.get("idempotency_key") or req["id"]
    attempts = int(req.get("attempts") or 0)
    read = op["method"] == "GET"
    # A request found "sent" was interrupted between sending and recording the answer: it ALWAYS gets one more send
    # (same idempotency key — the system replays its first answer), even past MAX_ATTEMPTS — never "failed" unasked.
    resend = req.get("status") == "sent"
    for i in range(int(op.get("tries", 3))):
        if attempts >= max_attempts and not resend:
            break
        resend = False
        attempts += 1
        _save(req, status="sent", attempts=attempts, idempotency_key=key)
        if read:
            st, out, replayed = fetch_all(m, op, base, path, q, key, secret)
        else:
            url = base + path + ("?" + urllib.parse.urlencode(q) if q else "")
            st, out, replayed = _send(url, op["method"], body, key, secret)
        if isinstance(st, int) and 200 <= st < 300:
            result = _safe_result(op, out, req)
            if _is_waiting(op, st, out):
                return _start_wait(req, op, out, result)
            _save(req, status="done", result=result, replayed=replayed, outcome=None, last_error=None, reason=None, completed_at=_now())
            return "done"
        if st == "broker":
            _save(req, status="failed", last_error=out, reason=out, completed_at=_now()); return "failed"
        oc, msg = outcome_of(m, st if st != "unreachable" else "unreachable", out if st != "unreachable" else {"error": out})
        if oc != "retry_later":
            return _reject(req, oc, msg, m, st)
        _save(req, status="pending", outcome="retry_later", last_error=f"{st}: {msg}")
        time.sleep(min(2 ** i, 8))
    if attempts >= max_attempts:
        _save(req, status="failed", reason=f"gave up after {attempts} attempts — last answer {req.get('last_error')}",
              completed_at=_now()); return "failed"
    return "pending"


SYSTEM_KEYS = ("source_url", "secret", "errors", "paging", "refusals")      # what a system mapping carries besides operations


def systems_from_records(tenant):
    """ADR-0161 A2.1: this organisation's systems as integration.system records — address, key name, errors, paging,
    refusals and `operations` (each system operation's translation). A system record is set per environment and is
    never part of a package: the same binding (which system performs a catalogue operation) points at the simulator
    in development and at the real system in production. Only the organisation's own, active records count."""
    systems = {}
    for r in _all("integration.system"):
        if not str(r.get("id", "")).startswith("ds:%s:" % tenant) or r.get("status", "active") != "active" or not r.get("name"):
            continue
        if not r.get("source_url"):
            print(f"  system {r['name']}: no address (source_url) — skipped", flush=True); continue
        systems[r["name"]] = dict({k: r[k] for k in SYSTEM_KEYS if r.get(k) is not None}, system=r["name"],
                                  operations=dict(r.get("operations") or {}))
    return systems


def merge_mappings(env_maps, systems):
    """Records win: a system record replaces that system's settings from MAPPING_JSON; its operations replace the
    MAPPING_JSON ones of the same name and keep the others. A system only MAPPING_JSON knows keeps working —
    organisations move over one system, or one operation, at a time."""
    out = {k: dict(v, operations=dict(v.get("operations") or {})) for k, v in env_maps.items()}
    for name, m in systems.items():
        base = out.get(name) or {"operations": {}}
        ops = dict(base.get("operations") or {}); ops.update(m.get("operations") or {})
        out[name] = dict(base, **{k: v for k, v in m.items() if k != "operations"}, operations=ops)
    return out


def load_mappings(allow_default=True):
    if os.environ.get("MAPPING_JSON"):
        cfg = json.loads(os.environ["MAPPING_JSON"])
        maps = cfg.get("systems") if isinstance(cfg, dict) and "systems" in cfg else (cfg if isinstance(cfg, list) else [cfg])
    elif not allow_default and not os.environ.get("MAPPING"):
        return {}                                      # the organisation's records describe its systems
    else:
        name = os.environ.get("MAPPING") or "sis"
        if name not in MAPPINGS:
            raise SystemExit(f"FAIL: no built-in mapping {name!r} (have {sorted(MAPPINGS)}); or set MAPPING_JSON")
        maps = [MAPPINGS[name]]
    out = {m["system"]: m for m in maps}
    if os.environ.get("SOURCE_URL") and len(out) == 1:
        next(iter(out.values()))["source_url"] = os.environ["SOURCE_URL"]
    return out


def main():
    cap = int(os.environ.get("MAX_PER_RUN") or 50); max_attempts = int(os.environ.get("MAX_ATTEMPTS") or 5)
    tenant = os.environ.get("TENANT") or (_call("/v1/context") or {}).get("tenant") or ""
    cat, binds = catalogue(), bindings(tenant)
    rec_systems = systems_from_records(tenant)
    env_maps = load_mappings(allow_default=not rec_systems)
    maps = merge_mappings(env_maps, rec_systems)
    if rec_systems:
        print("operation-runner: systems from records: %s (%d operations); from MAPPING_JSON only: %s" % (
            ", ".join(sorted(rec_systems)), sum(len(m["operations"]) for m in rec_systems.values()),
            ", ".join(sorted(set(env_maps) - set(rec_systems))) or "none"), flush=True)
    if not maps:
        print("operation-runner: no systems configured (no integration.system records, no MAPPING_JSON)"); return 0
    todo = []
    for req in pending():
        r = route(req, maps, cat, binds)
        if r is not None:
            todo.append((req, r))
    todo = todo[:cap]
    print(f"operation-runner: {', '.join(sorted(maps))} — {len(todo)} request(s) · catalogue {len(cat)} operation(s), "
          f"{len([b for b in binds.values() if b.get('system') in maps])} bound here", flush=True)
    counts = {}
    for req, r in todo:
        try:
            if r[0] == "reject":
                _save(req, status="rejected", outcome="invalid", reason=r[1], completed_at=_now()); out = "rejected"
            else:
                m, sysop, bid = r
                if bid:
                    req["system"], req["binding"] = m["system"], bid
                out = run_one(req, m, m["source_url"].rstrip("/"), max_attempts, sysop)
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
