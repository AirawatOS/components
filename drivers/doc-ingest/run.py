"""doc-ingest — knowledge ingest as a scheduled job (runs in the `documents` runtime).

A knowledge.ingest_request names a document — FILE (file_id: the original already in the filestore) or URL (an
allowed web host) — with its title, issuer, class, legal force and collection. Each run:

  0. RECLAIM: a request left `extracting` by a run that died (older than STUCK_MINUTES) goes back to pending
     (or failed, when out of attempts).
  1. NEW requests (pending, or failed by a TEMPORARY error with attempts < MAX_ATTEMPTS), at most MAX_NEW_PER_RUN:
     acquire the original, extract the text page by page, record the extraction quality, store the text and the
     page artifact, and write the knowledge.document → acquired.
  2. IN-PROGRESS requests: record where the downstream engines have got to —
       a current knowledge.version            → sectioned   (doc-chunk-version)
       every chunk of it has an embedding     → indexed     (embed-chunks)
       rule-extract marked it rules_proposed  → done        (rules counted against the CURRENT version only)

IDENTITY (0.2.5) — four distinct things, never confused:
  request       ds:<t>:knowledge/ingest_request/<x>   one ingestion OPERATION (a person or app asked for this)
  document      ds:<t>:knowledge/document/<doc_id>    the LOGICAL document; doc_id is assigned ONCE, at the first
                                                      claim, and written onto the request — every retry of that
                                                      request uses the same doc_id. Either the request names it
                                                      (an update, or the host assigned it) or it is
                                                      <title-slug>-<first 8 hex of sha256(request id)>: two requests
                                                      never share a document by accident (same title ≠ same document)
  version       ds:<t>:knowledge/version/<doc_id>-v<n> a revision, made by doc-chunk-version when the content changes
  content hash  sha256 of the extracted text (content_hash) and of the original bytes (source_hash); equal hashes =
                the same content. The filestore is content-addressed, so `blob` (the text's file id) agrees.
  A document is only ever written by the request that created it, or by a request that names it explicitly.

IDEMPOTENT RECOVERY (0.2.5): if the document already holds exactly this content (a retry after a crash between the
document write and the request update, an unchanged update), the document's downstream state — current_version,
status, sections, embeddings — is left untouched; only missing metadata is added. A changed content makes a new
version (the section engine re-sections it).

EXTRACTION QUALITY is separate from ingestion status (0.2.5): each PDF page is recorded (page number, text, status
ok | empty | failed, error) in a page artifact (pages_blob); the document carries extraction_quality {status
complete | partial, failed_pages, unexpected_empty_pages, requires_review}. A partial document is searchable but
rule-extract will not propose rules from it until someone approves it (extraction_quality.approved_by).

LIMITS the driver enforces itself (the documents runtime has no memory, network or user confinement on staging —
see docs/plans/university-tenant/08-doc-ingest-review.md): MAX_SOURCE_BYTES, MAX_PDF_PAGES, MAX_TEXT_CHARS,
MAX_DOCX_XML_BYTES + MAX_ZIP_RATIO, MAX_EXTRACT_SECONDS; web fetches only https on ALLOWED_HOSTS, each redirect
checked BEFORE it is followed.
"""
import base64, hashlib, io, json, os, re, signal, sys, time, unicodedata, urllib.error, urllib.parse, urllib.request

API = os.environ.get("AIRAWAT_API", "http://localhost:8080")
TOKEN = os.environ.get("RUN_TOKEN", "")
CID = "ds:airawatdeveloper:driver/doc-ingest"
FALLBACK_VERSION = "0.2.5"


def _int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


MAX_NEW = _int("MAX_NEW_PER_RUN", 1)
MAX_ATTEMPTS = 3
STUCK_MINUTES = 30
MAX_PDF_PAGES = _int("MAX_PDF_PAGES", 2000)
MAX_SOURCE_BYTES = _int("MAX_SOURCE_BYTES", 50 * 1024 * 1024)
MAX_TEXT_CHARS = _int("MAX_TEXT_CHARS", 5_000_000)
MAX_DOCX_XML_BYTES = _int("MAX_DOCX_XML_BYTES", 50 * 1024 * 1024)
MAX_ZIP_RATIO = _int("MAX_ZIP_RATIO", 100)
MAX_EXTRACT_SECONDS = _int("MAX_EXTRACT_SECONDS", 600)
MIN_TEXT_PAGES_PCT = _int("MIN_TEXT_PAGES_PCT", 50)
MAX_REDIRECTS = 5
UA = "AirawatOS/doc-ingest (+https://airawat.org)"
ALLOWED_HOSTS = {h.strip().lower() for h in (os.environ.get("ALLOWED_HOSTS") or "www.mohua.gov.in,mohua.gov.in").split(",") if h.strip()}
ACTIVE = ("acquired", "sectioned", "indexed", "rules_proposed")


class Permanent(Exception):
    """A failure retrying cannot fix — failed once, never retried."""


class Ctx:
    """The run's context, passed explicitly (no module globals): organisation, version, what was observed."""
    def __init__(self, tenant, version):
        self.tenant, self.version = tenant, version
        self.foreign_rows = 0                                   # platform-guarantee check (tenant scoping)

    @property
    def prefix(self):
        return "ds:%s:" % self.tenant


def _version():
    """The version that is running, for provenance: from the platform (the scheduler passes the installed version),
    else this component's meta.yaml, else the constant."""
    v = (os.environ.get("AIROS_COMPONENT_VERSION") or "").strip()
    if v:
        return v
    try:
        here = os.path.dirname(os.path.abspath(globals().get("__file__") or "run.py"))
        with open(os.path.join(here, "meta.yaml"), encoding="utf-8") as fh:
            m = re.search(r"(?m)^version:\s*([0-9][^\s#]*)", fh.read())
        if m:
            return m.group(1)
    except OSError:
        pass
    return FALLBACK_VERSION


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256(b):
    return "sha256:" + hashlib.sha256(b).hexdigest()


# ---- broker ------------------------------------------------------------------------------------------------------
def call(path, body, timeout=300):
    """POST to the broker; retries only TEMPORARY failures (5xx, connection). Writes are by record id, so a retried
    write replaces the same record; a retried file put stores the same content-addressed file."""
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


def query(ctx, scope, flt=None, own=True):
    """Every matching record, page by page (no silent cap). Filters are pushed to the broker. The broker scopes a
    component's queries to its organisation; a record of another organisation is never used — and for the
    organisation's OWN types (own=True) it is counted as a platform-guarantee violation and reported."""
    out, cursor = [], None
    while True:
        body = {"scope": scope, "schema": scope, "limit": 500}
        if flt:
            body["filter"] = flt
        if cursor:
            body["cursor"] = cursor
        r = call("/v1/query", body)
        out += [x.get("object") or x for x in (r.get("results") or [])]
        cursor = r.get("next_cursor")
        if not cursor:
            break
    mine = [o for o in out if str(o.get("id", "")).startswith(ctx.prefix)]
    if own and len(mine) != len(out):
        ctx.foreign_rows += len(out) - len(mine)
        print("  ! PLATFORM GUARANTEE: the broker returned %d %s records of another organisation — ignored"
              % (len(out) - len(mine), scope), flush=True)
    return mine


def read_one(scope, rid):
    """One record by id, or None when it does not exist. Any other failure is raised (temporary)."""
    try:
        return call("/v1/read", {"scope": scope, "id": rid}).get("object") or None
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def write(scope, obj):
    t = now()
    call("/v1/write", {"scope": scope, "id": obj["id"], "object": obj, "valid_time": {"from": t}, "asserted_at": t})


def put(raw):
    return call("/v1/file/put", {"content_b64": base64.b64encode(raw).decode()}, timeout=600)["id"]


def get_file(fid):
    raw = base64.b64decode(call("/v1/file/get", {"id": fid}, timeout=600)["content_b64"])
    if len(raw) > MAX_SOURCE_BYTES:
        raise Permanent("the file is %d MB — more than this organisation allows (%d MB)"
                        % (len(raw) // 2**20, MAX_SOURCE_BYTES // 2**20))
    return raw


# ---- web acquisition ---------------------------------------------------------------------------------------------
def check_url(url):
    """https on an allowed host and the default port — checked for the first address AND every redirect."""
    u = urllib.parse.urlparse(url)
    host = (u.hostname or "").lower()
    if u.scheme != "https":
        raise Permanent("only https web addresses are allowed (%s)" % u.scheme)
    if host not in ALLOWED_HOSTS:
        raise Permanent("web host %s is not allowed for this organisation (allowed: %s)" % (host, ", ".join(sorted(ALLOWED_HOSTS)) or "none"))
    if u.port not in (None, 443):
        raise Permanent("web address port %s is not allowed" % u.port)


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    """Validates each redirect target BEFORE following it (urllib would otherwise connect first)."""
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = urllib.parse.urljoin(req.full_url, newurl)
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_capped(resp, cap):
    n = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
    if n and n.isdigit() and int(n) > cap:
        raise Permanent("the web document is %d MB — more than allowed (%d MB)" % (int(n) // 2**20, cap // 2**20))
    buf = io.BytesIO()
    while True:
        chunk = resp.read(1 << 16)
        if not chunk:
            return buf.getvalue()
        buf.write(chunk)
        if buf.tell() > cap:
            raise Permanent("the web document is larger than allowed (%d MB)" % (cap // 2**20))


def fetch_url(url, opener=None):
    check_url(url)
    opener = opener or urllib.request.build_opener(_CheckedRedirect())
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=120) as r:
            return read_capped(r, MAX_SOURCE_BYTES)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404, 410):
            raise Permanent("the web address answered %s" % e.code)
        raise


# ---- extraction --------------------------------------------------------------------------------------------------
_AR = re.compile(r"[؀-ۿݐ-ݿࢠ-ࣿ]")
_AR_PRES = re.compile(r"[ﭐ-﷿ﹰ-﻿]")          # Arabic presentation forms (PDF glyph codes)
_AR_COMMON = ("في", "من", "على", "إلى", "أن", "التي", "الذي", "هذا", "هذه", "مع", "عن", "كل", "أو", "ذلك", "بين")


def arabic_share(text):
    letters = sum(1 for ch in text if ch.isalpha())
    return (len(_AR.findall(text)) + len(_AR_PRES.findall(text))) / letters if letters else 0.0


def arabic_check(text):
    """(text, None) if usable — presentation forms normalised — or (None, reason) for reversed-order Arabic."""
    if arabic_share(text) < 0.2:
        return text, None
    if _AR_PRES.search(text):
        text = unicodedata.normalize("NFKC", text)
    words = re.findall(r"[؀-ۿ]+", text)
    fwd = sum(1 for w in words if w in _AR_COMMON)
    rev = sum(1 for w in words if len(w) > 1 and w[::-1] in _AR_COMMON and w[::-1] != w)
    if rev >= 3 and rev > fwd:
        return None, ("the Arabic text in this PDF came out in reversed order (a PDF text-layer limitation) — "
                      "upload the Word (.docx), HTML or text version of the document")
    return text, None


class _Budget:
    """A wall-clock budget for a parser (SIGALRM; main thread on Unix — elsewhere unbounded, and said so)."""
    def __init__(self, seconds):
        self.seconds = seconds
        self.armed = hasattr(signal, "SIGALRM")

    def _hit(self, *_):
        raise Permanent("extracting the text took longer than %d seconds" % self.seconds)

    def __enter__(self):
        if self.armed:
            try:
                self.prev = signal.signal(signal.SIGALRM, self._hit); signal.alarm(self.seconds)
            except ValueError:                                  # not the main thread
                self.armed = False
        return self

    def __exit__(self, *exc):
        if self.armed:
            signal.alarm(0); signal.signal(signal.SIGALRM, self.prev)
        return False


def docx_text(raw):
    """The paragraphs of a Word document — the XML part's expanded size and compression ratio checked first."""
    import zipfile
    from xml.etree import ElementTree as ET
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
        info = zf.getinfo("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as e:
        raise Permanent("the Word file could not be read (%s)" % type(e).__name__)
    if info.file_size > MAX_DOCX_XML_BYTES:
        raise Permanent("the Word file expands to %d MB of text markup — more than allowed" % (info.file_size // 2**20))
    if info.compress_size and info.file_size / info.compress_size > MAX_ZIP_RATIO:
        raise Permanent("the Word file is compressed %d:1 — refused as unsafe to expand" % (info.file_size // info.compress_size))
    try:
        root = ET.fromstring(zf.read(info))
    except ET.ParseError as e:
        raise Permanent("the Word file's text could not be parsed (%s)" % e)
    W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    return "\n".join("".join(t.text or "" for t in p.iter(W_NS + "t")) for p in root.iter(W_NS + "p")).strip()


def _decode(raw):
    """UTF-8 (with or without a BOM); else Windows-1256 when it reads as Arabic; else Latin-1."""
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


def html_text(raw):
    import html as _h
    s = _decode(raw)
    s = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</?(p|div|h[1-6]|li|ul|ol|tr|table|section|article|blockquote|pre)\b[^>]*>", "\n", s)
    s = _h.unescape(re.sub(r"(?s)<[^>]+>", " ", s))
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in s.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def detect_format(req, raw):
    """The format from the request, else the file's own bytes and its extension (pdf, docx, html, txt)."""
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


def pdf_pages(raw):
    """Each page: {page, status ok|empty|failed, chars, text, error?}. Never silently drops a page."""
    import pypdf
    try:
        rd = pypdf.PdfReader(io.BytesIO(raw))
        if getattr(rd, "is_encrypted", False):
            raise Permanent("the PDF is encrypted")
        n = len(rd.pages)
    except Permanent:
        raise
    except Exception as e:
        raise Permanent("the PDF could not be read (%s)" % type(e).__name__)
    if n > MAX_PDF_PAGES:
        raise Permanent("the PDF has %d pages — more than this organisation allows (%d)" % (n, MAX_PDF_PAGES))
    pages = []
    for i, p in enumerate(rd.pages):
        try:
            t = p.extract_text() or ""
            pages.append({"page": i + 1, "status": "ok" if t.strip() else "empty", "chars": len(t), "text": t})
        except Permanent:
            raise
        except Exception as e:
            pages.append({"page": i + 1, "status": "failed", "chars": 0, "text": "", "error": "%s: %s" % (type(e).__name__, str(e)[:120])})
    return pages


def pdf_quality(pages):
    """The extraction quality of a PDF, or Permanent when it is mostly a scan."""
    n = len(pages)
    ok = [p["page"] for p in pages if p["status"] == "ok"]
    if not ok:
        raise Permanent("no readable text on any of the %d pages — a scanned PDF needs OCR" % n)
    if len(ok) * 100 < MIN_TEXT_PAGES_PCT * n:
        raise Permanent("only %d of %d pages have text — mostly a scan, needs OCR" % (len(ok), n))
    empty = [p["page"] for p in pages if p["status"] == "empty"]
    unexpected = [x for x in empty if ok[0] < x < ok[-1]]    # a blank first/last page is normal; one inside is not
    failed = [{"page": p["page"], "error": p.get("error")} for p in pages if p["status"] == "failed"]
    partial = bool(failed or unexpected)
    return {"status": "partial" if partial else "complete", "pages_total": n, "pages_with_text": len(ok),
            "empty_pages": empty, "unexpected_empty_pages": unexpected, "failed_pages": failed,
            "requires_review": partial}


def extract(raw, fmt):
    """(text, pages|None, quality) — under the time budget."""
    with _Budget(MAX_EXTRACT_SECONDS):
        if fmt == "pdf" or raw[:4] == b"%PDF":
            pages = pdf_pages(raw)
            quality = pdf_quality(pages)
            text = "\n\n".join(p["text"] for p in pages).strip()
        else:
            pages = None
            text = docx_text(raw) if fmt == "docx" else html_text(raw) if fmt in ("html", "htm") else _decode(raw).strip()
            quality = {"status": "complete", "pages_total": None, "requires_review": False}
    if len(text.strip()) < 20:
        raise Permanent("the document has almost no text (%d characters)" % len(text.strip()))
    if len(text) > MAX_TEXT_CHARS:
        raise Permanent("the document has %d characters of text — more than allowed (%d)" % (len(text), MAX_TEXT_CHARS))
    return text, pages, quality


# ---- identity ----------------------------------------------------------------------------------------------------
def slug(s):
    return (re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:40]).strip("-")


def assign_doc_id(req):
    """The logical document's id — the request's own (an update, or assigned by the host), else title slug + a
    fingerprint of the REQUEST id: stable across retries of this request, distinct for every other request."""
    if req.get("doc_id"):
        return req["doc_id"]
    base = slug(req.get("title")) if len(re.sub(r"[^a-z]", "", (req.get("title") or "").lower())) >= 3 else ""
    return "%s-%s" % (base or "doc", hashlib.sha256(str(req["id"]).encode()).hexdigest()[:8])


# ---- stages ------------------------------------------------------------------------------------------------------
META_FROM_REQUEST = ("title", "doc_class", "legal_force", "issuer", "collection", "source_doc", "citation_style", "jurisdiction")


def stage_new(ctx, req):
    """pending → acquired. Idempotent: the same request always targets the same document, and a document that
    already holds this content keeps its downstream state."""
    explicit = bool(req.get("doc_id"))
    doc_id = assign_doc_id(req)
    att = int(req.get("attempts") or 0) + 1
    req = dict(req, status="extracting", attempts=att, doc_id=doc_id, updated_at=now(), error=None)
    write("knowledge.ingest_request", req)                     # the claim: doc_id is fixed from here on

    did = "%sknowledge/document/%s" % (ctx.prefix, doc_id)
    prev = read_one("knowledge.document", did)
    if prev and not explicit and (prev.get("source") or {}).get("request") != req["id"]:
        raise Permanent("document id %s already belongs to another request — not overwritten" % doc_id)
    if prev and explicit and prev.get("status") == "retired":
        raise Permanent("the document %s is retired — restore it before updating" % doc_id)

    kind = req.get("source_kind") or ("url" if req.get("url") else "file")
    if kind == "url":
        raw = fetch_url(req["url"]); raw_id = put(raw)
    else:
        raw_id = req["file_id"]; raw = get_file(raw_id)
    fmt = detect_format(req, raw)
    text, pages, quality = extract(raw, fmt)
    text, why = arabic_check(text)
    if why:
        raise Permanent(why)
    lang = req.get("language") or ("ar" if arabic_share(text) >= 0.5 else None)
    text_id = put(text.encode("utf-8"))                       # content-addressed: the same text → the same id
    content_hash, source_hash = sha256(text.encode("utf-8")), sha256(raw)
    quality = dict(quality, checked_by={"component": CID, "version": ctx.version}, checked_at=now())
    pages_blob = put(json.dumps({"doc_id": doc_id, "request": req["id"], "format": fmt, "pages": pages},
                                ensure_ascii=False).encode("utf-8")) if pages else None
    meta = {k: req.get(k) for k in META_FROM_REQUEST if req.get(k) is not None}
    if lang:
        meta["language"] = lang

    same = bool(prev) and (prev.get("content_hash") == content_hash or prev.get("blob") == text_id)
    if same:                                                  # nothing new: never reset what the engines built
        upd = dict(prev, **meta)
        for k, v in (("content_hash", content_hash), ("source_hash", source_hash), ("pages_blob", pages_blob),
                     ("extraction_quality", quality)):
            if prev.get(k) is None and v is not None:
                upd[k] = v
        if upd != prev:
            write("knowledge.document", upd)
        outcome = "unchanged"
    else:
        t = now()
        doc = {"schema": "knowledge.document", "id": did, "doc_id": doc_id, "title": "Untitled document",
               "doc_class": "guideline", "legal_force": "advisory", "issuer": "", "jurisdiction": {"level": "national"},
               "citation_style": "paragraph", **meta,
               "source_blob": raw_id, "source_format": fmt, "source_filename": req.get("filename"), "source_bytes": len(raw),
               "format": "txt", "blob": text_id, "checksum": text_id, "content_hash": content_hash, "source_hash": source_hash,
               "pages_blob": pages_blob, "extraction_quality": quality,
               "text_derivation": {"from_blob": raw_id, "method": "extract-text(%s)" % fmt,
                                   "pages": len(pages) if pages else None, "by": {"component": CID, "version": ctx.version}, "at": t},
               "source": {"kind": kind, "url": req.get("url"), "filename": req.get("filename"), "added_by": req.get("requested_by"),
                          "request": req["id"], "retrieved_at": t, "driver": {"id": CID, "version": ctx.version}},
               "produced_by": {"component": CID, "version": ctx.version}, "status": "acquired", "tenant": ctx.tenant}
        doc = {k: v for k, v in doc.items() if v is not None}
        if prev:                                              # a new version of an existing document: keep its other
            keep = {k: v for k, v in prev.items() if k not in doc and k not in (  # fields (effective date, identifiers …)
                "current_version", "status", "error", "content_hash", "source_hash", "pages_blob", "extraction_quality")}
            doc = {**keep, **doc}
        write("knowledge.document", doc)                     # no current_version → the section engine re-sections it
        outcome = "new_version" if prev else "created"

    counts = {"pages": len(pages) if pages else None, "text_chars": len(text), "source_bytes": len(raw), "outcome": outcome,
              "extraction": quality["status"]}
    write("knowledge.ingest_request", dict(req, status="acquired", doc_ref=did, counts=counts, updated_at=now(), error=None))
    print("  ✓ %s: %s → %s (%s, extraction %s)" % (req.get("title"), "%d characters" % len(text), did, outcome, quality["status"]), flush=True)
    return outcome


def reclaim(ctx):
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - STUCK_MINUTES * 60))
    n = 0
    for r in query(ctx, "knowledge.ingest_request", {"status": "extracting"}):
        if str(r.get("updated_at") or "") < cutoff:
            out = int(r.get("attempts") or 0) >= MAX_ATTEMPTS
            write("knowledge.ingest_request", dict(r, status="failed" if out else "pending", stage="extract", updated_at=now(),
                  error=("stopped while extracting, %d attempts" % int(r.get("attempts") or 0)) if out else "a run stopped while extracting — tried again"))
            print("  ↺ %s: stuck in extracting → %s" % (r.get("title"), "failed" if out else "pending"), flush=True)
            n += 1
    return n


def reconcile(ctx, active):
    """Where each in-progress document has got to — reading only what concerns these documents."""
    docs = {r["doc_id"]: read_one("knowledge.document", "%sknowledge/document/%s" % (ctx.prefix, r["doc_id"])) for r in active if r.get("doc_id")}
    vers = {d["current_version"]: read_one("knowledge.version", d["current_version"]) for d in docs.values() if d and d.get("current_version")}
    hashes = {c.get("chunk_hash") for v in vers.values() if v for c in (v.get("chunks") or [])}
    embedded = {e.get("chunk_hash") for e in query(ctx, "knowledge.embedding")} & hashes if hashes else set()
    rules = query(ctx, "governance.rule", own=False) if any(r.get("status") == "rules_proposed" for r in active) else []
    for r in active:
        d = docs.get(r.get("doc_id"))
        if not d:
            continue
        st, counts = r["status"], dict(r.get("counts") or {})
        v = vers.get(d.get("current_version"))
        cur = [c.get("chunk_hash") for c in (v.get("chunks") or [])] if v else []
        if v:
            counts["sections"] = len(cur)
            counts["indexed"] = sum(1 for h in cur if h in embedded)
            if st == "acquired":
                st = "sectioned"
            if st == "sectioned" and cur and counts["indexed"] >= len(cur):
                st = "indexed"
        if st == "rules_proposed":                           # only rules cited to THIS version's sections
            cs = set(cur)
            counts["rules_proposed"] = sum(1 for x in rules if (x.get("source") or {}).get("doc") == d["id"]
                                           and (x.get("source") or {}).get("chunk_hash") in cs)
            st = "done"
        if st != r["status"] or counts != (r.get("counts") or {}):
            write("knowledge.ingest_request", dict(r, status=st, counts=counts, updated_at=now()))
            print("  · %s: %s → %s %s" % (r.get("title"), r["status"], st, counts), flush=True)


def observed_confinement():
    """What the platform actually enforces on this run (logged with the result, never relied on)."""
    mem = None
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(p) as fh:
                v = fh.read().strip()
            mem = None if v in ("max", "") or int(v) > 1 << 50 else int(v)
            break
        except (OSError, ValueError):
            continue
    return {"uid": os.getuid() if hasattr(os, "getuid") else None, "memory_limit": mem, "root_writable": os.access("/", os.W_OK)}


def run_tenant():
    """The run's organisation: the environment when the scheduler sets it, else the broker (/v1/context)."""
    t = (os.environ.get("WRITE_TENANT") or os.environ.get("TENANT") or "").strip()
    if t:
        return t
    try:
        req = urllib.request.Request(API + "/v1/context", headers={"X-Run-Token": TOKEN})
        return (json.loads(urllib.request.urlopen(req, timeout=15).read() or b"{}").get("tenant") or "").strip()
    except (urllib.error.URLError, ValueError) as e:
        print("  ! could not ask the broker for the run's organisation: %s" % e, flush=True)
        return ""


def main():
    tenant = run_tenant()
    if not tenant:
        raise SystemExit("FATAL: no organisation for this run (WRITE_TENANT / TENANT, or the broker's /v1/context)")
    ctx = Ctx(tenant, _version())
    conf = observed_confinement()
    print("tenant=%s · doc-ingest %s · confinement observed %s" % (tenant, ctx.version, conf), flush=True)
    reclaimed = reclaim(ctx)
    new = query(ctx, "knowledge.ingest_request", {"status": "pending"}) + [
        r for r in query(ctx, "knowledge.ingest_request", {"status": "failed"})
        if int(r.get("attempts") or 0) < MAX_ATTEMPTS and not r.get("doc_ref")]
    done_new = 0
    for r in sorted(new, key=lambda x: str(x.get("requested_at") or ""))[:MAX_NEW]:
        try:
            stage_new(ctx, r); done_new += 1
        except Permanent as e:
            write("knowledge.ingest_request", dict(r, status="failed", stage="extract", attempts=MAX_ATTEMPTS,
                                                   doc_id=r.get("doc_id") or assign_doc_id(r),
                                                   error=(str(e) + " (not retried)")[:300], updated_at=now()))
            print("  ✗ %s: %s (not retried)" % (r.get("title"), str(e)[:200]), flush=True)
        except Exception as e:                              # temporary: tried again later, up to MAX_ATTEMPTS
            att = int(r.get("attempts") or 0) + 1
            write("knowledge.ingest_request", dict(r, status="failed", stage="extract", attempts=att,
                                                   doc_id=r.get("doc_id") or assign_doc_id(r),
                                                   error=("%s: %s" % (type(e).__name__, e))[:300], updated_at=now()))
            print("  ✗ %s (attempt %d of %d): %s" % (r.get("title"), att, MAX_ATTEMPTS, str(e)[:200]), flush=True)
    active = [r for s in ACTIVE for r in query(ctx, "knowledge.ingest_request", {"status": s})]
    if active:
        reconcile(ctx, active)
    print("RESULT: " + json.dumps({"extracted": done_new, "reclaimed": reclaimed, "in_progress": len(active),
                                   "version": ctx.version, "foreign_rows_ignored": ctx.foreign_rows, "confinement": conf}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
