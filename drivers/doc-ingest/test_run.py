"""doc-ingest 0.2.4 tests — the broker is faked; run: python3 -m unittest test_run (from this directory)."""
import io, json, os, sys, time, unittest, urllib.error, zipfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run as R


class Broker:
    def __init__(self, page=2):
        self.db, self.files, self.page = {}, {}, page

    def call(self, path, body, timeout=300):
        if path == "/v1/query":
            rows = sorted((o for o in self.db.values() if o.get("schema") == body["scope"]), key=lambda o: o["id"])
            i = int(body.get("cursor") or 0); n = self.page
            return {"results": [{"object": o} for o in rows[i:i + n]], "next_cursor": str(i + n) if i + n < len(rows) else None}
        if path == "/v1/write":
            self.db[body["id"]] = dict(body["object"], schema=body["scope"]); return {}
        if path == "/v1/read":
            if body["id"] not in self.db:
                raise urllib.error.HTTPError("u", 404, "nf", {}, None)
            return {"object": self.db[body["id"]]}
        if path == "/v1/file/put":
            k = "f%d" % len(self.files); self.files[k] = body["content_b64"]; return {"id": k}
        if path == "/v1/file/get":
            return {"content_b64": self.files[body["id"]]}
        raise AssertionError(path)


def b64(b):
    import base64; return base64.b64encode(b).decode()


class T(unittest.TestCase):
    def setUp(self):
        self.b = Broker(); R.call = self.b.call; R.T = "u"

    def req(self, rid, raw, **kw):
        fid = "src-" + rid; self.b.files[fid] = b64(raw)
        o = {"schema": "knowledge.ingest_request", "id": "ds:u:knowledge/ingest_request/" + rid, "title": kw.pop("title", "Library hours"),
             "status": "pending", "attempts": 0, "file_id": fid, "source_kind": "file", "requested_at": "2026-12-05T00:00:00Z", **kw}
        self.b.db[o["id"]] = o; return o["id"]

    def test_version_is_real(self):
        self.assertEqual(R.VER, "0.2.4")

    def test_html_keeps_structure(self):
        t, _ = R.extract_text(b"<html><body><h1>Title</h1><h2>Hours</h2><p>Open 8am.</p><p>Closed Fri.</p><ul><li>a</li><li>b</li></ul></body></html>", "html")
        self.assertEqual([l for l in t.split("\n") if l], ["Title", "Hours", "Open 8am.", "Closed Fri.", "a", "b"])

    def test_decode_cp1256_arabic(self):
        raw = "مكتبة الجامعة مفتوحة من الساعة الثامنة صباحا".encode("cp1256")
        self.assertIn("مكتبة", R.extract_text(raw, "txt")[0])

    def test_permanent_failure_not_retried(self):
        rid = self.req("short", b"hi")
        R.main()
        r = self.b.db[rid]
        self.assertEqual((r["status"], r["attempts"]), ("failed", R.MAX_ATTEMPTS)); self.assertIn("not retried", r["error"])
        R.main(); self.assertEqual(self.b.db[rid]["attempts"], R.MAX_ATTEMPTS)          # never picked up again

    def test_temporary_failure_retried(self):
        rid = self.req("tmp", b"x" * 100)
        orig = R.get_file
        R.get_file = lambda fid: (_ for _ in ()).throw(urllib.error.URLError("down"))
        try:
            R.main()
        finally:
            R.get_file = orig
        r = self.b.db[rid]; self.assertEqual((r["status"], r["attempts"]), ("failed", 1))
        R.main(); self.assertEqual(self.b.db[rid]["status"], "acquired")

    def test_stuck_extracting_reclaimed(self):
        rid = self.req("stuck", b"The library is open from eight to ten on weekdays.", status="extracting", attempts=1, updated_at="2026-01-01T00:00:00Z")
        fresh = self.req("fresh", b"x" * 50, status="extracting", attempts=1, updated_at=R.now())
        R.main()
        self.assertEqual(self.b.db[rid]["status"], "acquired")           # reclaimed and processed in the same run
        self.assertEqual(self.b.db[fresh]["status"], "extracting")       # a recent one is left alone

    def test_stuck_out_of_attempts_fails(self):
        rid = self.req("dead", b"x" * 50, status="extracting", attempts=3, updated_at="2026-01-01T00:00:00Z")
        R.main(); self.assertEqual(self.b.db[rid]["status"], "failed")

    def test_update_keeps_other_fields(self):
        did = "ds:u:knowledge/document/hours"
        self.b.db[did] = {"schema": "knowledge.document", "id": did, "doc_id": "hours", "effective_from": "2026-09-01",
                          "identifiers": {"ref": "LIB-1"}, "current_version": "v1", "status": "chunked", "title": "Old"}
        self.req("upd", b"<p>The library is now open until midnight.</p>", doc_id="hours", filename="hours.html", source_doc="ds:u:doc/document/d1")
        R.main()
        d = self.b.db[did]
        self.assertEqual((d["effective_from"], d["identifiers"], d["title"], d["source_doc"]), ("2026-09-01", {"ref": "LIB-1"}, "Library hours", "ds:u:doc/document/d1"))
        self.assertIsNone(d.get("current_version")); self.assertEqual(d["status"], "acquired")
        self.assertEqual(d["produced_by"]["version"], "0.2.4")

    def test_host_not_allowed_is_permanent(self):
        with self.assertRaises(R.Permanent):
            R.fetch_url("https://example.org/x.pdf")

    def test_bad_docx_is_permanent(self):
        with self.assertRaises(R.Permanent):
            R.extract_text(b"PK\x03\x04 not a zip", "docx")

    def test_docx(self):
        bio = io.BytesIO(); z = zipfile.ZipFile(bio, "w")
        z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Para one</w:t></w:r></w:p><w:p><w:r><w:t>Para two</w:t></w:r></w:p></w:body></w:document>'); z.close()
        self.assertEqual(R.extract_text(bio.getvalue(), "docx")[0], "Para one\nPara two")

    def test_paging_reads_everything(self):
        for i in range(7):
            self.b.db["ds:u:x/%d" % i] = {"schema": "s", "id": "ds:u:x/%d" % i}
        self.b.db["ds:other:x/1"] = {"schema": "s", "id": "ds:other:x/1"}
        self.assertEqual(len(R.mine("s")), 7)

    def test_reconcile_only_in_progress(self):
        did = "ds:u:knowledge/document/a"
        self.b.db[did] = {"schema": "knowledge.document", "id": did, "doc_id": "a", "current_version": "ds:u:v/1"}
        self.b.db["ds:u:v/1"] = {"schema": "knowledge.version", "id": "ds:u:v/1", "chunks": [{"chunk_hash": "h1"}, {"chunk_hash": "h2"}]}
        for h in ("h1", "h2", "zz"):
            self.b.db["ds:u:e/" + h] = {"schema": "knowledge.embedding", "id": "ds:u:e/" + h, "chunk_hash": h}
        rid = "ds:u:knowledge/ingest_request/a"
        self.b.db[rid] = {"schema": "knowledge.ingest_request", "id": rid, "title": "A", "status": "acquired", "doc_id": "a"}
        R.main()
        self.assertEqual((self.b.db[rid]["status"], self.b.db[rid]["counts"]["indexed"]), ("indexed", 2))


if __name__ == "__main__":
    unittest.main()
