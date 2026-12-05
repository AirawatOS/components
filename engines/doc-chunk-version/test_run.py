"""doc-chunk-version 0.2.0 — offline tests against the aos SDK's in-memory platform (no live services).
Run: PYTHONPATH=../../_common python test_run.py"""
import os, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.argv[0] = os.path.join(HERE, "run.py")                 # ctx.component reads this component's meta.yaml
import aos                                                  # noqa: E402
from aos import Ctx                                         # noqa: E402
import run as R                                             # noqa: E402

T = "uni"
NUMBERED = "\n".join("%d.%d Library rule on borrowing\nBody text of clause %d.%d about the library." % (c, s, c, s)
                     for c in (1, 2) for s in (1, 2, 3, 4))


class Base(unittest.TestCase):
    def setUp(self):
        self.store = {}
        self.cx = Ctx.in_memory(self.store, tenant=T)
        self.tok = aos._current.set(self.cx)
        os.environ.pop("DOC_ID", None); R.ONLY_DOC = None

    def tearDown(self):
        aos._current.reset(self.tok)

    def doc(self, did, text, **extra):
        blob = self.cx.file.put(text.encode()) if text is not None else extra.pop("blob", None)
        d = {"schema": "knowledge.document", "id": "ds:%s:knowledge/document/%s" % (T, did), "doc_id": did,
             "blob": blob, "citation_style": "paragraph", "status": "acquired", "title": did, "tenant": T}
        d.update(extra); self.store[d["id"]] = d
        return d["id"]

    def versions(self, did):
        return sorted([o for o in self.store.values() if o.get("schema") == "knowledge.version" and o["doc_id"] == did],
                      key=lambda v: v["version_no"])

    def run_once(self):
        return R.main()


class Tests(Base):
    def test_new_document_gets_v1_chunks_and_provenance(self):
        did = self.doc("rules", NUMBERED)
        self.run_once()
        v = self.versions("rules")
        self.assertEqual([x["version_no"] for x in v], [1])
        d = self.store[did]
        self.assertEqual((d["status"], d["current_version"]), ("chunked", v[0]["id"]))
        self.assertEqual(v[0]["produced_by"]["component"], "ds:airawatdeveloper:engine/doc-chunk-version")
        self.assertEqual(v[0]["produced_by"]["version"], "0.2.0")
        chunks = [o for o in self.store.values() if o.get("schema") == "knowledge.chunk"]
        self.assertTrue(chunks and all(c["locator"]["kind"] == "eid" for c in chunks if c["locator"].get("eid") != "front"))

    def test_scheduled_run_skips_documents_that_have_a_version(self):
        self.doc("done", NUMBERED, current_version="ds:uni:knowledge/version/done-v1", status="chunked")
        self.run_once()
        self.assertEqual(self.versions("done"), [])

    def test_failed_document_is_not_retried_by_the_schedule_but_can_be_named(self):
        bad = self.doc("broken", None, blob="sha2-256:" + "0" * 64)
        self.run_once()
        self.assertEqual(self.store[bad]["status"], "failed")
        seen = []
        real = R.chunk_document
        R.chunk_document = lambda d: (seen.append(d["doc_id"]), real(d))[1]
        try:
            self.run_once()                                  # scheduled: skipped
            self.assertEqual(seen, [])
            R.ONLY_DOC = "broken"; self.run_once()           # named explicitly: tried again
            self.assertEqual(seen, ["broken"])
        finally:
            R.chunk_document = real; R.ONLY_DOC = None

    def test_rerun_same_content_mints_no_new_version(self):
        did = self.doc("rules", NUMBERED)
        self.run_once()
        self.store[did].pop("current_version")              # doc-ingest re-acquired the same content
        self.run_once()
        self.assertEqual(len(self.versions("rules")), 1)
        self.assertEqual(self.store[did]["current_version"], self.versions("rules")[0]["id"])

    def test_changed_content_mints_v2_sharing_unchanged_chunks(self):
        did = self.doc("rules", NUMBERED)
        self.run_once()
        newblob = self.cx.file.put(NUMBERED.replace("clause 2.4", "clause 2.4 (amended)").encode())
        self.store[did].update(blob=newblob); self.store[did].pop("current_version")
        self.run_once()
        v1, v2 = self.versions("rules")
        self.assertEqual((v2["version_no"], v2["supersedes"]), (2, v1["id"]))
        shared = {c["chunk_hash"] for c in v1["chunks"]} & {c["chunk_hash"] for c in v2["chunks"]}
        self.assertEqual(len(shared), len(v2["chunks"]) - 1)

    def test_existing_version_is_never_overwritten(self):
        did = self.doc("rules", NUMBERED)
        vid = "ds:%s:knowledge/version/rules-v1" % T
        self.store[vid] = {"schema": "knowledge.version", "id": vid, "doc_id": "rules-other-key", "version_no": 1,
                           "root_hash": "sha2-256:old", "chunks": []}   # invisible to the doc_id query
        self.run_once()
        self.assertEqual(self.store[vid]["root_hash"], "sha2-256:old")
        self.assertEqual(self.store[did]["status"], "failed")
        self.assertIn("refusing to overwrite", self.store[did]["error"])

    def test_one_bad_document_does_not_stop_the_others(self):
        bad = self.doc("broken", None, blob="sha2-256:" + "0" * 64)
        good = self.doc("rules", NUMBERED)
        self.run_once()
        self.assertEqual(self.store[bad]["status"], "failed")
        self.assertEqual(self.store[good]["status"], "chunked")

    def test_status_change_keeps_fields_another_writer_changed(self):
        did = self.doc("rules", NUMBERED)
        real_query = self.cx.query
        def query_then_rename(schema, where=None):
            rows = real_query(schema, where)
            if schema == "knowledge.version":                # mid-run: someone renames the document
                self.store[did]["title"] = "Library rules (renamed)"
            return rows
        self.cx.query = query_then_rename
        self.run_once()
        self.assertEqual(self.store[did]["title"], "Library rules (renamed)")
        self.assertEqual(self.store[did]["status"], "chunked")

    def test_other_organisations_documents_are_ignored(self):
        self.store["ds:other:knowledge/document/x"] = {"schema": "knowledge.document", "id": "ds:other:knowledge/document/x",
                                                       "doc_id": "x", "blob": self.cx.file.put(NUMBERED.encode())}
        self.run_once()
        self.assertEqual(self.versions("x"), [])

    def test_arabic_numbered_clauses_still_recognised(self):
        ar = "\n".join("%d.%d مكتبة الجامعة\nنص البند %d.%d عن ساعات العمل." % (c, s, c, s) for c in (1, 2) for s in (1, 2, 3))
        self.doc("ar", ar)
        self.run_once()
        kinds = {c["locator"]["kind"] for c in self.versions("ar")[0]["chunks"]}
        self.assertEqual(kinds, {"eid"})


if __name__ == "__main__":
    unittest.main(verbosity=1)
