"""doc-ingest 0.2.5 tests — a fake broker (content-addressed files, filtered + paged queries, 404 on read) and a fake
pypdf (pages scripted as text / failure / delay). Run from this directory: python3 -m unittest -v test_run"""
import base64, hashlib, io, json, os, sys, time, types, unittest, urllib.error, urllib.request, urllib.response, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


# ---- fake pypdf: b"%PDF" + JSON list of pages: "text" | {"raise": msg} | {"sleep": s, "text": t} ------------------
class _Page:
    def __init__(self, spec): self.spec = spec

    def extract_text(self):
        s = self.spec
        if isinstance(s, dict):
            if "raise" in s:
                raise ValueError(s["raise"])
            time.sleep(s.get("sleep", 0)); return s.get("text", "")
        return s


class _Reader:
    def __init__(self, fh):
        raw = fh.read()
        if not raw.startswith(b"%PDF"):
            raise ValueError("not a pdf")
        self.pages = [_Page(p) for p in json.loads(raw[4:].decode() or "[]")]
        self.is_encrypted = False


sys.modules["pypdf"] = types.SimpleNamespace(PdfReader=_Reader)
import run as R  # noqa: E402

LONG = "The library is open from eight in the morning until ten at night on weekdays."


def pdf(*pages):
    return b"%PDF" + json.dumps(list(pages)).encode()


class Crash(BaseException):
    """A process dying mid-run (not an Exception: nothing in the driver catches it)."""


class Broker:
    def __init__(self, page=3):
        self.db, self.files, self.page, self.writes, self.crash_on = {}, {}, page, [], None

    def call(self, path, body, timeout=300):
        if path == "/v1/query":
            flt = body.get("filter") or {}
            rows = sorted((o for o in self.db.values() if o.get("schema") == body["scope"]
                           and all(o.get(k) == v for k, v in flt.items())), key=lambda o: o["id"])
            i = int(body.get("cursor") or 0)
            return {"results": [{"object": o} for o in rows[i:i + self.page]],
                    "next_cursor": str(i + self.page) if i + self.page < len(rows) else None}
        if path == "/v1/write":
            if self.crash_on and self.crash_on(body):
                self.crash_on = None; raise Crash()
            self.writes.append(body["id"])
            self.db[body["id"]] = json.loads(json.dumps(dict(body["object"], schema=body["scope"])))
            return {}
        if path == "/v1/read":
            if body["id"] not in self.db:
                raise urllib.error.HTTPError("u", 404, "nf", {}, None)
            return {"object": json.loads(json.dumps(self.db[body["id"]]))}
        if path == "/v1/file/put":
            raw = base64.b64decode(body["content_b64"]); k = hashlib.sha256(raw).hexdigest()
            self.files[k] = raw; return {"id": k}
        if path == "/v1/file/get":
            return {"content_b64": base64.b64encode(self.files[body["id"]]).decode()}
        raise AssertionError(path)


class Base(unittest.TestCase):
    T = "u"

    def setUp(self):
        self.b = Broker(); R.call = self.b.call
        os.environ["TENANT"] = self.T; os.environ.pop("AIROS_COMPONENT_VERSION", None)
        self._saved = {k: getattr(R, k) for k in ("MAX_SOURCE_BYTES", "MAX_TEXT_CHARS", "MAX_EXTRACT_SECONDS", "MIN_TEXT_PAGES_PCT")}
        self.ctx = R.Ctx(self.T, "0.2.5")

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(R, k, v)

    def req(self, rid, raw, **kw):
        fid = hashlib.sha256(raw).hexdigest(); self.b.files[fid] = raw
        o = {"schema": "knowledge.ingest_request", "id": "ds:u:knowledge/ingest_request/" + rid, "title": kw.pop("title", "Library hours"),
             "status": "pending", "attempts": 0, "file_id": fid, "source_kind": "file", "requested_at": "2026-12-05T00:00:00Z", **kw}
        self.b.db[o["id"]] = o; return o["id"]

    def doc_of(self, rid):
        return self.b.db["ds:u:knowledge/document/" + self.b.db[rid]["doc_id"]]

    def downstream(self, doc_id, hashes=("h1", "h2")):
        """What doc-chunk-version + embed-chunks would have done: a current version + embeddings."""
        did = "ds:u:knowledge/document/" + doc_id; vid = "ds:u:knowledge/version/%s-v1" % doc_id
        self.b.db[vid] = {"schema": "knowledge.version", "id": vid, "doc_id": doc_id, "version_no": 1, "chunks": [{"chunk_hash": h} for h in hashes]}
        for h in hashes:
            self.b.db["ds:u:knowledge/embedding/" + h] = {"schema": "knowledge.embedding", "id": "ds:u:knowledge/embedding/" + h, "chunk_hash": h}
        d = self.b.db[did]; d.update(current_version=vid, status="chunked"); return vid

    def age(self, rid):
        self.b.db[rid]["updated_at"] = "2026-01-01T00:00:00Z"


# ---- 1. recovery after partial writes ------------------------------------------------------------------------------
class Recovery(Base):
    def test_crash_after_document_write_then_downstream_then_reclaim(self):
        rid = self.req("a", LONG.encode())
        self.b.crash_on = lambda body: body["id"] == rid and body["object"].get("status") == "acquired"
        with self.assertRaises(Crash):
            R.main()                                        # died after the document write, before the request update
        self.assertEqual(self.b.db[rid]["status"], "extracting")
        doc_id = self.b.db[rid]["doc_id"]; did = "ds:u:knowledge/document/" + doc_id
        vid = self.downstream(doc_id)                       # the section + embedding engines ran meanwhile
        before = json.loads(json.dumps(self.b.db[did])); n_doc_writes = self.b.writes.count(did)
        self.age(rid); R.main()                              # 30 minutes later: reclaimed and re-run
        after = self.b.db[did]
        self.assertEqual(after, before, "the document must not be rewritten")
        self.assertEqual(self.b.writes.count(did), n_doc_writes)
        self.assertEqual((after["current_version"], after["status"]), (vid, "chunked"))
        r = self.b.db[rid]
        self.assertEqual(r["doc_id"], doc_id)                # the same document, not a second one
        self.assertEqual(r["counts"]["outcome"], "unchanged")
        self.assertEqual(r["status"], "indexed")             # and progress continues from where the engines are
        self.assertEqual(len([k for k in self.b.db if k.startswith("ds:u:knowledge/document/")]), 1)

    def test_crash_before_document_write(self):
        rid = self.req("b", LONG.encode())
        self.b.crash_on = lambda body: body["id"].startswith("ds:u:knowledge/document/")
        with self.assertRaises(Crash):
            R.main()
        doc_id = self.b.db[rid]["doc_id"]
        self.age(rid); R.main()
        self.assertEqual(self.b.db[rid]["doc_id"], doc_id)
        self.assertEqual(self.doc_of(rid)["status"], "acquired")
        self.assertEqual(self.b.db[rid]["counts"]["outcome"], "created")

    def test_recent_extracting_left_alone_and_exhausted_fails(self):
        fresh = self.req("c", LONG.encode(), status="extracting", attempts=1, updated_at=R.now())
        dead = self.req("d", LONG.encode(), status="extracting", attempts=3, updated_at="2026-01-01T00:00:00Z")
        R.main()
        self.assertEqual(self.b.db[fresh]["status"], "extracting")
        self.assertEqual(self.b.db[dead]["status"], "failed")

    def test_temporary_failure_retries_with_the_same_document_id(self):
        rid = self.req("e", LONG.encode())
        orig = R.get_file
        R.get_file = lambda fid: (_ for _ in ()).throw(urllib.error.URLError("down"))
        try:
            R.main()
        finally:
            R.get_file = orig
        first = self.b.db[rid]; self.assertEqual((first["status"], first["attempts"]), ("failed", 1))
        R.main()
        self.assertEqual(self.b.db[rid]["doc_id"], first["doc_id"])
        self.assertEqual(self.b.db[rid]["status"], "acquired")

    def test_permanent_failure_not_retried(self):
        rid = self.req("f", b"hi")
        R.main(); R.main()
        r = self.b.db[rid]
        self.assertEqual((r["status"], r["attempts"]), ("failed", R.MAX_ATTEMPTS)); self.assertIn("not retried", r["error"])


# ---- 2. identity ---------------------------------------------------------------------------------------------------
class Identity(Base):
    T60 = "Undergraduate admissions policy for international students"

    def test_same_long_title_two_documents(self):
        a = self.req("a", LONG.encode(), title=self.T60 + " 2025"); b = self.req("b", (LONG + " Weekends too.").encode(), title=self.T60 + " 2026")
        R.MAX_NEW = 5
        try:
            R.main()
        finally:
            R.MAX_NEW = 1
        self.assertNotEqual(self.b.db[a]["doc_id"], self.b.db[b]["doc_id"])
        self.assertEqual(self.doc_of(a)["source"]["request"], a); self.assertEqual(self.doc_of(b)["source"]["request"], b)

    def test_document_of_another_request_is_never_overwritten(self):
        rid = self.req("x", LONG.encode())
        doc_id = R.assign_doc_id(self.b.db[rid]); did = "ds:u:knowledge/document/" + doc_id
        self.b.db[did] = {"schema": "knowledge.document", "id": did, "doc_id": doc_id, "title": "Other", "source": {"request": "ds:u:knowledge/ingest_request/other"}}
        R.main()
        self.assertEqual(self.b.db[did]["title"], "Other")
        self.assertIn("belongs to another request", self.b.db[rid]["error"])

    def test_explicit_update_new_content_keeps_other_fields(self):
        did = "ds:u:knowledge/document/hours"
        self.b.db[did] = {"schema": "knowledge.document", "id": did, "doc_id": "hours", "effective_from": "2026-09-01", "title": "Old",
                          "current_version": "ds:u:knowledge/version/hours-v1", "status": "chunked", "content_hash": "sha256:old"}
        rid = self.req("u", b"<p>The library is now open until midnight on weekdays.</p>", doc_id="hours", filename="h.html", source_doc="ds:u:doc/document/d1")
        R.main()
        d = self.b.db[did]
        self.assertEqual((d["effective_from"], d["title"], d["source_doc"]), ("2026-09-01", "Library hours", "ds:u:doc/document/d1"))
        self.assertNotIn("current_version", d); self.assertEqual(self.b.db[rid]["counts"]["outcome"], "new_version")

    def test_explicit_update_same_content_is_a_no_op_for_downstream(self):
        rid0 = self.req("v0", LONG.encode()); R.main(); doc_id = self.b.db[rid0]["doc_id"]
        vid = self.downstream(doc_id)
        rid = self.req("v1", LONG.encode(), doc_id=doc_id, title="Library opening hours")
        R.main()
        d = self.b.db["ds:u:knowledge/document/" + doc_id]
        self.assertEqual((d["current_version"], d["status"], d["title"]), (vid, "chunked", "Library opening hours"))
        self.assertEqual(self.b.db[rid]["counts"]["outcome"], "unchanged")

    def test_update_of_retired_refused(self):
        did = "ds:u:knowledge/document/gone"
        self.b.db[did] = {"schema": "knowledge.document", "id": did, "doc_id": "gone", "status": "retired"}
        rid = self.req("r", LONG.encode(), doc_id="gone"); R.main()
        self.assertEqual(self.b.db[did]["status"], "retired"); self.assertIn("retired", self.b.db[rid]["error"])

    def test_arabic_and_stability(self):
        r = {"id": "ds:u:knowledge/ingest_request/q1", "title": "دليل الطالب"}
        self.assertRegex(R.assign_doc_id(r), r"^doc-[0-9a-f]{8}$")
        self.assertEqual(R.assign_doc_id(r), R.assign_doc_id(dict(r)))
        self.assertNotEqual(R.assign_doc_id(r), R.assign_doc_id(dict(r, id=r["id"] + "x")))

    def test_hashes_recorded(self):
        rid = self.req("h", LONG.encode()); R.main(); d = self.doc_of(rid)
        self.assertEqual(d["content_hash"], "sha256:" + hashlib.sha256(LONG.encode()).hexdigest())
        self.assertTrue(d["source_hash"].startswith("sha256:")); self.assertEqual(d["produced_by"]["version"], R._version())


# ---- 3. extraction quality -----------------------------------------------------------------------------------------
class Quality(Base):
    def test_partial_pdf_recorded_per_page(self):
        rid = self.req("p", pdf("Page one " + LONG, {"raise": "bad font"}, "", "Page four " + LONG, "Page five " + LONG, ""))
        R.main()
        d = self.doc_of(rid); q = d["extraction_quality"]
        self.assertEqual(q["status"], "partial"); self.assertTrue(q["requires_review"])
        self.assertEqual([f["page"] for f in q["failed_pages"]], [2]); self.assertIn("bad font", q["failed_pages"][0]["error"])
        self.assertEqual(q["unexpected_empty_pages"], [3]); self.assertEqual(q["empty_pages"], [3, 6])
        art = json.loads(self.b.files[d["pages_blob"]])
        self.assertEqual([(p["page"], p["status"]) for p in art["pages"]], [(1, "ok"), (2, "failed"), (3, "empty"), (4, "ok"), (5, "ok"), (6, "empty")])
        self.assertTrue(art["pages"][0]["text"].startswith("Page one"))
        self.assertEqual(self.b.db[rid]["counts"]["extraction"], "partial")

    def test_blank_last_page_is_complete(self):
        rid = self.req("q", pdf(LONG, LONG, "")); R.main()
        self.assertEqual(self.doc_of(rid)["extraction_quality"]["status"], "complete")

    def test_short_valid_pdf_accepted(self):
        rid = self.req("s", pdf("Notice: the library closes at 6pm on 12 December.")); R.main()
        self.assertEqual(self.b.db[rid]["status"], "acquired")

    def test_scan_refused(self):
        rid = self.req("t", pdf("", "", "")); R.main()
        self.assertIn("OCR", self.b.db[rid]["error"])

    def test_mostly_scan_refused(self):
        rid = self.req("m", pdf(LONG, "", "", "", LONG)); R.main()   # 2 of 5 pages < 50 %
        self.assertIn("mostly a scan", self.b.db[rid]["error"])

    def test_rule_extract_holds_partial(self):
        import importlib.util
        os.environ.setdefault("RUN_TOKEN", "test")
        spec = importlib.util.spec_from_file_location("rx", os.path.join(HERE, "..", "..", "engines", "rule-extract", "run.py"))
        rx = importlib.util.module_from_spec(spec); spec.loader.exec_module(rx)
        self.assertFalse(rx.eligible({"extraction_quality": {"status": "partial", "requires_review": True}}))
        self.assertTrue(rx.eligible({"extraction_quality": {"status": "partial", "requires_review": True, "approved_by": "user://u/ks"}}))
        self.assertTrue(rx.eligible({"extraction_quality": {"status": "complete", "requires_review": False}}))
        self.assertTrue(rx.eligible({}))                     # documents ingested before 0.2.5

    def test_html_structure_and_cp1256(self):
        t, _, q = R.extract(b"<html><h1>Title</h1><p>Open 8am every weekday.</p><ul><li>a</li><li>b</li></ul></html>", "html")
        self.assertEqual([l for l in t.split("\n") if l], ["Title", "Open 8am every weekday.", "a", "b"]); self.assertEqual(q["status"], "complete")
        self.assertIn("مكتبة", R.extract("مكتبة الجامعة مفتوحة من الساعة الثامنة صباحا".encode("cp1256"), "txt")[0])


# ---- 4. web acquisition: redirects + size --------------------------------------------------------------------------
class Web(Base):
    def test_check_url(self):
        R.check_url("https://www.mohua.gov.in/a.pdf")
        for bad in ("http://www.mohua.gov.in/a.pdf", "https://evil.example/a.pdf", "https://www.mohua.gov.in:8443/a.pdf", "file:///etc/passwd"):
            with self.assertRaises(R.Permanent, msg=bad):
                R.check_url(bad)

    def test_redirect_checked_before_following(self):
        h = R._CheckedRedirect()
        req = urllib.request.Request("https://www.mohua.gov.in/a.pdf")
        with self.assertRaises(R.Permanent):
            h.redirect_request(req, None, 302, "Found", {}, "https://evil.example/a.pdf")
        with self.assertRaises(R.Permanent):
            h.redirect_request(req, None, 302, "Found", {}, "http://www.mohua.gov.in/a.pdf")   # downgrade
        self.assertIsNotNone(h.redirect_request(req, None, 302, "Found", {}, "/b.pdf"))       # same host: followed

    def test_redirect_through_a_real_opener_never_connects_to_the_bad_host(self):
        connected = []

        class FakeHTTPS(urllib.request.HTTPSHandler):
            def https_open(self, req):
                connected.append(req.host)
                if req.host == "www.mohua.gov.in":
                    import email.message
                    hdr = email.message.Message(); hdr["Location"] = "https://evil.example/x"
                    resp = urllib.response.addinfourl(io.BytesIO(b""), hdr, req.full_url, 302)
                    resp.msg = "Found"; return resp
                return urllib.response.addinfourl(io.BytesIO(b"secret"), {}, req.full_url, 200)
        opener = urllib.request.build_opener(FakeHTTPS(), R._CheckedRedirect())
        with self.assertRaises(R.Permanent):
            R.fetch_url("https://www.mohua.gov.in/a.pdf", opener=opener)
        self.assertEqual(connected, ["www.mohua.gov.in"])

    def test_size_caps(self):
        R.MAX_SOURCE_BYTES = 1000

        class Resp:
            def __init__(self, n, cl=None):
                self.left, self.headers = n, {"Content-Length": str(cl)} if cl else {}

            def read(self, k):
                k = min(k, self.left); self.left -= k; return b"x" * k
        with self.assertRaises(R.Permanent):
            R.read_capped(Resp(10, cl=5000), R.MAX_SOURCE_BYTES)      # declared too large: refused before reading
        with self.assertRaises(R.Permanent):
            R.read_capped(Resp(5000), R.MAX_SOURCE_BYTES)             # undeclared: stopped while streaming
        self.assertEqual(len(R.read_capped(Resp(500), R.MAX_SOURCE_BYTES)), 500)


# ---- 5. resource exhaustion ----------------------------------------------------------------------------------------
class Resources(Base):
    def _docx(self, xml):
        bio = io.BytesIO(); z = zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED); z.writestr("word/document.xml", xml); z.close(); return bio.getvalue()

    def test_docx_bomb_refused(self):
        bomb = self._docx("<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'>" + " " * 5_000_000 + "</w:document>")
        with self.assertRaises(R.Permanent) as e:
            R.extract(bomb, "docx")
        self.assertIn("compressed", str(e.exception))

    def test_docx_ok_and_broken(self):
        ok = self._docx('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Para one of the handbook</w:t></w:r></w:p><w:p><w:r><w:t>Para two</w:t></w:r></w:p></w:body></w:document>')
        self.assertEqual(R.extract(ok, "docx")[0], "Para one of the handbook\nPara two")
        with self.assertRaises(R.Permanent):
            R.extract(b"PK\x03\x04 not a zip", "docx")

    def test_oversized_file_refused_not_retried(self):
        R.MAX_SOURCE_BYTES = 100
        rid = self.req("big", ("x" * 500).encode()); R.main()
        self.assertEqual(self.b.db[rid]["attempts"], R.MAX_ATTEMPTS); self.assertIn("more than this organisation allows", self.b.db[rid]["error"])

    def test_too_much_text_refused(self):
        R.MAX_TEXT_CHARS = 100
        with self.assertRaises(R.Permanent):
            R.extract(("y" * 500).encode(), "txt")

    def test_parse_time_budget(self):
        if not hasattr(__import__("signal"), "SIGALRM"):
            self.skipTest("no SIGALRM on this platform")
        R.MAX_EXTRACT_SECONDS = 1
        with self.assertRaises(R.Permanent) as e:
            R.extract(pdf(LONG, {"sleep": 3, "text": LONG}), "pdf")
        self.assertIn("longer than", str(e.exception))


# ---- 6. platform guarantees the driver depends on (checked from the driver's side) ---------------------------------
class Platform(Base):
    def test_foreign_rows_ignored_and_reported(self):
        self.b.db["ds:other:knowledge/ingest_request/z"] = {"schema": "knowledge.ingest_request", "id": "ds:other:knowledge/ingest_request/z", "status": "pending"}
        rows = R.query(self.ctx, "knowledge.ingest_request", {"status": "pending"})
        self.assertEqual(rows, []); self.assertEqual(self.ctx.foreign_rows, 1)

    def test_paging_reads_everything(self):
        for i in range(10):
            self.b.db["ds:u:x/%02d" % i] = {"schema": "s", "id": "ds:u:x/%02d" % i}
        self.assertEqual(len(R.query(self.ctx, "s")), 10)

    def test_version_from_platform(self):
        os.environ["AIROS_COMPONENT_VERSION"] = "9.9.9"
        self.assertEqual(R._version(), "9.9.9")

    def test_rules_counted_against_current_version_only(self):
        rid = self.req("r", LONG.encode()); R.main(); doc_id = self.b.db[rid]["doc_id"]; did = "ds:u:knowledge/document/" + doc_id
        self.downstream(doc_id, hashes=("h1",))
        for i, h in enumerate(("h1", "h1", "old")):
            self.b.db["ds:airawat:rule/%d" % i] = {"schema": "governance.rule", "id": "ds:airawat:rule/%d" % i, "source": {"doc": did, "chunk_hash": h}}
        self.b.db[rid]["status"] = "rules_proposed"
        R.reconcile(self.ctx, [self.b.db[rid]])
        self.assertEqual(self.b.db[rid]["counts"]["rules_proposed"], 0)   # shared rules of another steward are not ours
        for i, h in enumerate(("h1", "h1", "old")):
            self.b.db["ds:u:rule/%d" % i] = {"schema": "governance.rule", "id": "ds:u:rule/%d" % i, "source": {"doc": did, "chunk_hash": h}}
        self.b.db[rid]["status"] = "rules_proposed"
        R.reconcile(self.ctx, [self.b.db[rid]])
        self.assertEqual(self.b.db[rid]["counts"]["rules_proposed"], 2)

    def test_confinement_observed(self):
        c = R.observed_confinement()
        self.assertIn("uid", c); self.assertIn("root_writable", c)


if __name__ == "__main__":
    unittest.main()
