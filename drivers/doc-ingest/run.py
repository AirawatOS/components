"""doc-ingest — knowledge ingest as a scheduled job (runs in the `documents` runtime).

A knowledge.ingest_request names a document — FILE (file_id: the original already in the filestore) or URL (an
official source) — with its title, issuer, class, legal force and an optional norm-extraction focus. Each run:

  1. NEW requests (status pending, or failed with attempts < 3), at most MAX_NEW_PER_RUN (1): get the original
     (filestore, or the URL directly — large PDFs exceed the broker's fetch cap), extract the text (pypdf), store
     the text (and a URL's original) in the filestore, write knowledge.document (status acquired) → acquired.
  2. IN-PROGRESS requests: read where the downstream engines have got to and record it —
       a current knowledge.version            → sectioned   (doc-chunk-version)
       every chunk of it has an embedding     → indexed     (embed-chunks)   — rule-extract picks these up
       rule-extract marked it rules_proposed  → done        (with the number of proposed rules)
Idempotent; every stage writes the request's status, counts and any error, so a restart resumes. Never fabricates
text: a PDF with no extractable text (a scan) fails with that reason.

0.2.4 (review 2026-12-05): only TEMPORARY failures are retried (network, a busy service) — a permanent one (no text,
reversed Arabic, host not allowed, unreadable file, too large) is failed once, not retried; a request left `extracting`
by a run that died is reclaimed after 30 minutes; provenance names the real version; an update keeps the document's
other fields (effective date, identifiers, supersedes …); HTML keeps its paragraphs and headings as lines; records are
read page by page (no silent cap); allowed web hosts come from configuration (ALLOWED_HOSTS); non-UTF-8 text is read
as Windows-1256/Latin-1 rather than garbled; PDFs over MAX_PDF_PAGES pages are refused.
"""
import hashlib
import base64, io, json, os, re, sys, time, unicodedata, urllib.error, urllib.parse, urllib.request

API = os.environ.get("AIRAWAT_API", "http://localhost:8080")
TOKEN = os.environ.get("RUN_TOKEN", "")
T = os.environ.get("WRITE_TENANT") or os.environ.get("TENANT") or ""
CID = "ds:airawatdeveloper:driver/doc-ingest"


def _version():
    """0.2.4: the real version for provenance — from this component's own meta.yaml, else the constant."""
    try:
        here = os.path.dirname(os.path.abspath(globals().get("__file__") or "run.py"))
        with open(os.path.join(here, "meta.yaml"), encoding="utf-8") as fh:
            m = re.search(r"(?m)^version:\s*([0-9][^\s#]*)", fh.read())
        if m:
            return m.group(1)
    except Exception:
        pass
    return "0.2.4"


VER = _version()
MAX_NEW = int(os.environ.get("MAX_NEW_PER_RUN") or 1)
MAX_ATTEMPTS = 3
STUCK_MINUTES = 30                                              # 0.2.4: an `extracting` request older than this is reclaimed
MAX_PDF_PAGES = int(os.environ.get("MAX_PDF_PAGES") or 2000)
UA = "AirawatOS/doc-ingest (+https://airawat.org)"
# 0.2.4: web hosts a request may name come from configuration (they must also be in the declared egress, which the
# broker enforces); the old default kept for organisations that relied on it.
ALLOWED_HOSTS = {h.strip().lower() for h in (os.environ.get("ALLOWED_HOSTS") or "www.mohua.gov.in,mohua.gov.in").split(",") if h.strip()}


class Permanent(Exception):
    """0.2.4: a failure that retrying cannot fix — failed once, never retried."""


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def call(path, body, timeout=300):
    for a in range(4):
        req = urllib.request.Request(API + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Run-Token": TOKEN})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=timeout).read() or b"{}")
        except urllib.error.HTTPError as e:
            if e.code >= 500 and a < 3:
                time.sleep(2 * (a + 1)); continue
            raise
        except urllib.error.URLError:
            if a < 3:
                time.sleep(2 * (a + 1)); continue
            raise


def mine(scope, flt=None):
    """0.2.4: every row of a type in this organisation, page by page (no silent cap)."""
    out, cursor = [], None
    while True:
        r = call("/v1/query", {"scope": scope, "limit": 500, **({"filter": flt} if flt else {}), **({"cursor": cursor} if cursor else {})})
        out += [x.get("object") or x for x in (r.get("results") or [])]
        cursor = r.get("next_cursor")
        if not cursor:
            return [o for o in out if str(o.get("id", "")).startswith("ds:%s:" % T)]


def write(scope, obj):
    t = now()
    call("/v1/write", {"scope": scope, "id": obj["id"], "object": obj, "valid_time": {"from": t}, "asserted_at": t})


def put(raw):
    return call("/v1/file/put", {"content_b64": base64.b64encode(raw).decode()}, timeout=600)["id"]


def get_file(fid):
    return base64.b64decode(call("/v1/file/get", {"id": fid}, timeout=600)["content_b64"])


def fetch_url(url):
    host = urllib.parse.urlparse(url).hostname or ""
    if host not in ALLOWED_HOSTS:
        raise Permanent("web host %s is not allowed for this organisation (allowed: %s)" % (host, ", ".join(sorted(ALLOWED_HOSTS)) or "none"))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=120) as r:
            if (r.geturl() and (urllib.parse.urlparse(r.geturl()).hostname or "") not in ALLOWED_HOSTS):
                raise Permanent("redirected outside the allowed hosts: %s" % r.geturl())
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code in (404, 410, 401, 403):
            raise Permanent("the web address answered %s" % e.code)
        raise


_AR = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_AR_PRES = re.compile(r"[\uFB50-\uFDFF\uFE70-\uFEFF]")          # Arabic presentation forms (PDF glyph codes)
_AR_COMMON = ("في", "من", "على", "إلى", "أن", "التي", "الذي", "هذا", "هذه", "مع", "عن", "كل", "أو", "ذلك", "بين")


def arabic_share(text):
    letters = sum(1 for ch in text if ch.isalpha())
    return (len(_AR.findall(text)) + len(_AR_PRES.findall(text))) / letters if letters else 0.0


def arabic_check(text):
    """0.2.0: (text, None) if usable — Arabic presentation forms normalised to ordinary letters — or (None, reason) when
    the Arabic came out of a PDF in reversed order (a text-layer limitation of PDF extraction): never index garbled text."""
    if arabic_share(text) < 0.2:
        return text, None
    if _AR_PRES.search(text):
        text = unicodedata.normalize("NFKC", text)
    words = re.findall(r"[\u0600-\u06FF]+", text)
    fwd = sum(1 for w in words if w in _AR_COMMON)
    rev = sum(1 for w in words if len(w) > 1 and w[::-1] in _AR_COMMON and w[::-1] != w)
    if rev >= 3 and rev > fwd:
        return None, ("the Arabic text in this PDF came out in reversed order (a PDF text-layer limitation) — "
                      "upload the Word (.docx), HTML or text version of the document")
    return text, None


def docx_text(raw):
    """0.2.0: the paragraphs of a Word document (standard library only: the .docx zip's word/document.xml)."""
    import zipfile
    from xml.etree import ElementTree as ET
    W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    root = ET.fromstring(zipfile.ZipFile(io.BytesIO(raw)).read("word/document.xml"))
    paras = ["".join(t.text or "" for t in p.iter(W_NS + "t")) for p in root.iter(W_NS + "p")]
    return "\n".join(paras).strip()


def detect_format(req, raw):
    """0.2.0: the format from the request, else the file's own bytes and its extension (pdf, docx, html, txt)."""
    if req.get("format"):
        return str(req["format"]).lower()
    name = str(req.get("filename") or req.get("url") or "").lower().split("?")[0]
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    if raw[:4] == b"%PDF" or ext == "pdf":
        return "pdf"
    if raw[:2] == b"PK" and (ext == "docx" or b"word/document.xml" in raw[:4096] or ext == ""):
        return "docx"
    head = raw.lstrip()[:20].lower()
    if ext in ("html", "htm") or head.startswith((b"<!doctype html", b"<html")):
        return "html"
    return "txt"


def extract_text(raw, fmt):
    if fmt == "docx":
        try:
            return docx_text(raw), None
        except Exception as e:                                # not a readable Word file
            raise Permanent("the Word file could not be read (%s)" % type(e).__name__)
    if fmt == "pdf" or raw[:4] == b"%PDF":
        import pypdf
        try:
            rd = pypdf.PdfReader(io.BytesIO(raw))
            n = len(rd.pages)
        except Exception as e:
            raise Permanent("the PDF could not be read (%s)" % type(e).__name__)
        if n > MAX_PDF_PAGES:
            raise Permanent("the PDF has %d pages — more than this organisation allows (%d)" % (n, MAX_PDF_PAGES))
        pages = []
        for i, p in enumerate(rd.pages):
            try:
                pages.append(p.extract_text() or "")
            except Exception:
                pages.append("")
        return "\n\n".join(pages).strip(), len(rd.pages)
    if fmt in ("html", "htm"):
        import html as _h
        s = _decode(raw)
        s = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", s)
        s = re.sub(r"(?i)<br\s*/?>", "\n", s)                                   # 0.2.4: keep the structure —
        s = re.sub(r"(?i)</?(p|div|h[1-6]|li|ul|ol|tr|table|section|article|blockquote|pre)\b[^>]*>", "\n", s)   # blocks become lines
        s = _h.unescape(re.sub(r"(?s)<[^>]+>", " ", s))
        lines = [re.sub(r"[ \t\u00a0]+", " ", ln).strip() for ln in s.split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip(), None
    return _decode(raw).strip(), None


def _decode(raw):
    """0.2.4: UTF-8 (with or without a BOM); else Windows-1256 when it reads as Arabic; else Latin-1 — never silently garbled."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        t = raw.decode("cp1256")
        if arabic_share(t) >= 0.2:
            return t
    except UnicodeDecodeError:
        pass
    return raw.decode("latin-1")


def slug(s):
    return (re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:40]) or "document"


def doc_slug(req):
    """0.2.1: a document id from its title — but a title in a non-Latin script (Arabic …) has no Latin letters, and
    gave "document" (or "2026-27") for every such document, so they overwrote each other. Then the request's own
    unique id tail is used instead."""
    s = slug(req.get("title"))
    latin = re.sub(r"[^a-z]", "", (req.get("title") or "").lower())   # the title's own Latin letters, not slug()'s default
    if len(latin) >= 3:
        return s
    tail = str(req.get("id") or "").rsplit("/", 1)[-1]
    return slug(tail) if tail and slug(tail) != "document" else (s + "-" + hashlib.sha256((req.get("title") or "").encode("utf-8")).hexdigest()[:10]).strip("-")


def stage_new(req):
    """pending → acquired: the original + the extracted text in the filestore, and the knowledge.document."""
    att = int(req.get("attempts") or 0) + 1
    write("knowledge.ingest_request", dict(req, status="extracting", attempts=att, updated_at=now(), error=None))
    kind = req.get("source_kind") or ("url" if req.get("url") else "file")
    if kind == "url":
        raw = fetch_url(req["url"]); raw_id = put(raw)
    else:
        raw_id = req["file_id"]; raw = get_file(raw_id)
    fmt = detect_format(req, raw)                            # 0.2.0: pdf | docx | html | txt
    text, pages = extract_text(raw, fmt)
    if (fmt == "pdf" and len(text) < 200) or len(text.strip()) < 20:   # 0.2.2: the scan check is for PDFs; short text documents (an FAQ entry) are fine
        raise Permanent(("no readable text extracted (%d characters from a %s) — a scanned PDF needs OCR" % (len(text), fmt)) if fmt == "pdf"
                           else ("the document has almost no text (%d characters)" % len(text.strip())))
    text, why = arabic_check(text)                          # 0.2.0: never index reversed Arabic
    if why:
        raise Permanent(why)
    lang = req.get("language") or ("ar" if arabic_share(text) >= 0.5 else None)
    text_id = put(text.encode("utf-8"))
    doc_id = req.get("doc_id") or doc_slug(req)
    t = now()
    prev = {}                                               # 0.2.4: an update keeps the document's other fields
    try:
        prev = call("/v1/read", {"scope": "knowledge.document", "id": "ds:%s:knowledge/document/%s" % (T, doc_id)}).get("object") or {}
    except urllib.error.HTTPError as e:                     # not there yet → a new document; anything else is temporary
        if e.code != 404:
            raise
    doc = {"schema": "knowledge.document", "id": "ds:%s:knowledge/document/%s" % (T, doc_id), "doc_id": doc_id,
           "title": req.get("title") or "Untitled document", "doc_class": req.get("doc_class") or "guideline",
           "legal_force": req.get("legal_force") or "advisory", "issuer": req.get("issuer") or "",
           "jurisdiction": req.get("jurisdiction") or {"level": "national"},
           "citation_style": req.get("citation_style") or "paragraph",
           "source_blob": raw_id, "source_format": fmt, "source_filename": req.get("filename"), "source_bytes": len(raw),
           "format": "txt", "blob": text_id, "checksum": text_id,
           "text_derivation": {"from_blob": raw_id, "method": "extract-text(%s)" % fmt, "pages": pages,
                               "by": {"component": CID, "version": VER}, "at": t},
           "source": {"kind": kind, "url": req.get("url"), "filename": req.get("filename"), "added_by": req.get("requested_by"),
                      "request": req["id"], "retrieved_at": t, "driver": {"id": CID, "version": VER}},
           "produced_by": {"component": CID, "version": VER}, "status": "acquired", "current_version": None, "tenant": T,
           "collection": req.get("collection"), "language": lang,             # 0.2.0: ADR-0159 collection + language
           "source_doc": req.get("source_doc")}                                # 0.2.3: published from Docs (G-41)
    doc = {k: v for k, v in doc.items() if v is not None}
    if prev:                                                # 0.2.4: fields this request does not set are kept (effective date,
        keep = {k: v for k, v in prev.items() if k not in doc and k not in ("current_version", "status", "error",   # identifiers,
                "retired_reason", "retired_by", "retired_at")}                                                  # supersedes …)
        doc = {**keep, **doc, "current_version": None}      # the section engine re-sections a document with no current version
    write("knowledge.document", doc)
    write("knowledge.ingest_request", dict(req, status="acquired", attempts=att, doc_id=doc_id, doc_ref=doc["id"],
          counts={"pages": pages, "text_chars": len(text), "source_bytes": len(raw)}, updated_at=now(), error=None))
    print("  ✓ %s: %s%d characters → %s" % (req.get("title"), ("%s pages, " % pages) if pages else "", len(text), doc["id"]), flush=True)


def reconcile(reqs, docs, versions, chunks, embeds, rules):
    """Record where each in-progress document has got to in the downstream engines."""
    by_doc = {d.get("doc_id"): d for d in docs}
    vers = {v.get("id"): v for v in versions}
    emb_hashes = {e.get("chunk_hash") for e in embeds}
    for r in reqs:
        if r.get("status") not in ("acquired", "sectioned", "indexed", "rules_proposed"):
            continue
        d = by_doc.get(r.get("doc_id"))
        if not d:
            continue
        st, counts = r["status"], dict(r.get("counts") or {})
        v = vers.get(d.get("current_version"))
        if v:
            hashes = [c.get("chunk_hash") for c in (v.get("chunks") or [])]
            counts["sections"] = len(hashes)
            counts["indexed"] = sum(1 for h in hashes if h in emb_hashes)
            if st == "acquired":
                st = "sectioned"
            if st == "sectioned" and hashes and counts["indexed"] >= len(hashes):
                st = "indexed"                                   # rule-extract picks this up
        if st == "rules_proposed":
            counts["rules_proposed"] = sum(1 for x in rules if (x.get("source") or {}).get("doc") == d["id"])
            st = "done"
        if st != r["status"] or counts != (r.get("counts") or {}):
            write("knowledge.ingest_request", dict(r, status=st, counts=counts, updated_at=now()))
            print("  · %s: %s → %s %s" % (r.get("title"), r["status"], st, counts), flush=True)


def run_tenant():
    """0.2.0: the run's organisation — the environment when the scheduler sets it, else the broker (/v1/context), so a
    Studio sandbox Test works too. Never a default organisation."""
    try:
        req = urllib.request.Request(API + "/v1/context", headers={"X-Run-Token": TOKEN})
        return (json.loads(urllib.request.urlopen(req, timeout=15).read() or b"{}").get("tenant") or "").strip()
    except Exception:
        return ""


def main():
    global T
    T = T or run_tenant()
    if not T:
        raise SystemExit("FATAL: no tenant for this run (WRITE_TENANT / TENANT, or the broker's /v1/context)")
    reqs = mine("knowledge.ingest_request")
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - STUCK_MINUTES * 60))
    for r in reqs:                                          # 0.2.4: a run that died left it `extracting` — reclaim it
        if r.get("status") == "extracting" and str(r.get("updated_at") or "") < cutoff:
            done = int(r.get("attempts") or 0) >= MAX_ATTEMPTS
            r.update(status="failed" if done else "pending", stage="extract", updated_at=now(),
                     error=("stopped while extracting, %d attempts" % int(r.get("attempts") or 0)) if done else "a run stopped while extracting — tried again")
            write("knowledge.ingest_request", r)
            print("  ↺ %s: stuck in extracting → %s" % (r.get("title"), r["status"]), flush=True)
    new = [r for r in reqs if r.get("status") == "pending"
           or (r.get("status") == "failed" and int(r.get("attempts") or 0) < MAX_ATTEMPTS and not r.get("doc_ref"))]
    print("tenant=%s · %d requests · %d new" % (T, len(reqs), len(new)), flush=True)
    done_new = 0
    for r in sorted(new, key=lambda x: str(x.get("requested_at") or ""))[:MAX_NEW]:
        try:
            stage_new(r); done_new += 1
        except Permanent as e:                              # 0.2.4: retrying cannot fix it
            write("knowledge.ingest_request", dict(r, status="failed", stage="extract", attempts=MAX_ATTEMPTS,
                                                   error=(str(e) + " (not retried)")[:300], updated_at=now()))
            print("  ✗ %s: %s (not retried)" % (r.get("title"), str(e)[:200]), flush=True)
        except Exception as e:                              # temporary: tried again on a later run, up to MAX_ATTEMPTS
            att = int(r.get("attempts") or 0) + 1
            write("knowledge.ingest_request", dict(r, status="failed", stage="extract", attempts=att,
                                                   error=str(e)[:300], updated_at=now()))
            print("  ✗ %s (attempt %d of %d): %s" % (r.get("title"), att, MAX_ATTEMPTS, str(e)[:200]), flush=True)
    active = [r for r in mine("knowledge.ingest_request") if r.get("status") in ("acquired", "sectioned", "indexed", "rules_proposed")]
    if active:                                              # 0.2.4: only the documents in progress, read page by page
        ids = {r.get("doc_id") for r in active}
        docs = [d for d in mine("knowledge.document") if d.get("doc_id") in ids]
        vids = {d.get("current_version") for d in docs if d.get("current_version")}
        vers = [v for v in mine("knowledge.version") if v.get("id") in vids]
        hashes = {c.get("chunk_hash") for v in vers for c in (v.get("chunks") or [])}
        embeds = [e for e in mine("knowledge.embedding") if e.get("chunk_hash") in hashes] if hashes else []
        rules = mine("governance.rule") if any(r.get("status") == "rules_proposed" for r in active) else []
        reconcile(active, docs, vers, [], embeds, rules)
    print("RESULT: " + json.dumps({"extracted": done_new, "in_progress": len(active)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
