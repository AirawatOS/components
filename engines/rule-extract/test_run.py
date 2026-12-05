"""rule-extract 0.2.0 — offline tests against the aos SDK's in-memory platform. Run: PYTHONPATH=../../_common python test_run.py"""
import json, os, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.argv[0] = os.path.join(HERE, "run.py")
import aos                                                  # noqa: E402
from aos import Ctx, Reject, Temporary                      # noqa: E402
import run as R                                             # noqa: E402

T = "uni"
RULE = {"statement": "Borrowers may hold at most 10 books.", "rule_type": "threshold", "subject": "loans",
        "applies_to": "library.loans", "metric": "books_on_loan", "operator": "<=", "value": "10", "unit": "books"}


class Model:
    def __init__(self, answer=None, fail=False):
        self.answer, self.fail, self.calls = answer if answer is not None else [RULE], fail, 0

    def __call__(self, messages, max_tokens=900):
        self.calls += 1
        if self.fail:
            raise Reject("broker POST /v1/complete → 503: no provider")
        return {"content": json.dumps(self.answer), "model": "kimi-k3", "receipt": "rc-%d" % self.calls}


class Tests(unittest.TestCase):
    def setUp(self):
        self.store = {}
        self.cx = Ctx.in_memory(self.store, tenant=T)
        self.model = Model(); self.cx._caps["complete"] = self.model
        self.tok = aos._current.set(self.cx)
        R.DOC_ID = None

    def tearDown(self):
        aos._current.reset(self.tok)

    def put(self, o):
        self.store[o["id"]] = o
        return o["id"]

    def document(self, did="rules", eids=("chp_1__sec_1-1",), quality=None, request_status="indexed", tenant=T):
        chunks = []
        for k, eid in enumerate(eids):
            h = "sha2-256:%s%02d" % (did, k)
            self.put({"schema": "knowledge.chunk", "id": "ds:%s:knowledge/chunk/%s%d" % (tenant, did, k), "chunk_hash": h,
                      "doc_id": did, "text": "Clause %d: at most 10 books." % k, "locator": {"kind": "eid", "eid": eid, "number": "1.%d" % (k + 1)}})
            chunks.append({"chunk_hash": h, "index": k, "locator": {"kind": "eid", "eid": eid, "number": "1.%d" % (k + 1)}})
        vid = self.put({"schema": "knowledge.version", "id": "ds:%s:knowledge/version/%s-v1" % (tenant, did), "doc_id": did,
                        "version_no": 1, "chunks": chunks})
        doc = {"schema": "knowledge.document", "id": "ds:%s:knowledge/document/%s" % (tenant, did), "doc_id": did,
               "title": "Library rules", "issuer": "Library", "legal_force": "mandatory", "current_version": vid}
        if quality:
            doc["extraction_quality"] = quality
        self.put(doc)
        if request_status:
            self.put({"schema": "knowledge.ingest_request", "id": "ds:%s:knowledge/ingest_request/%s" % (tenant, did),
                      "doc_id": did, "status": request_status, "title": "Library rules"})
        return doc["id"]

    def rules(self):
        return [o for o in self.store.values() if o.get("schema") == "governance.rule"]

    def test_proposes_a_cited_rule_with_real_provenance_and_hands_back_the_request(self):
        self.document()
        R.main()
        (r,) = self.rules()
        self.assertEqual((r["status"], r["value"], r["source"]["eid"]), ("proposed", [10], "chp_1__sec_1-1"))
        self.assertEqual(r["produced_by"], {"component": "ds:airawatdeveloper:engine/rule-extract", "version": "0.2.0", "model": "kimi-k3"})
        self.assertEqual(r["source"]["derived_via"], "rc-1")
        rq = self.store["ds:uni:knowledge/ingest_request/rules"]
        self.assertEqual((rq["status"], rq["counts"]["rules_extracted"], rq["title"]), ("rules_proposed", 1, "Library rules"))

    def test_progress_keeps_counts_written_meanwhile_and_respects_a_moved_request(self):
        self.document()
        rid = "ds:uni:knowledge/ingest_request/rules"
        real = self.model.__call__
        def model_and_doc_ingest_writes(messages, max_tokens=900):
            self.store[rid] = dict(self.store[rid], counts={"pages": 12})     # doc-ingest writes while we extract
            return real(messages, max_tokens)
        self.cx._caps["complete"] = model_and_doc_ingest_writes
        R.main()
        self.assertEqual(self.store[rid]["counts"], {"pages": 12, "rules_extracted": 1})
        self.store[rid] = dict(self.store[rid], status="indexed")
        def model_and_retire(messages, max_tokens=900):
            self.store[rid] = dict(self.store[rid], status="retired")
            return real(messages, max_tokens)
        self.cx._caps["complete"] = model_and_retire
        self.store["ds:uni:knowledge/version/rules-v1"]["chunks"][0]["locator"]["eid"] = "new"
        self.store["ds:uni:knowledge/chunk/rules0"]["locator"]["eid"] = "new"
        self.store["ds:uni:knowledge/chunk/rules0"]["chunk_hash"] = self.store["ds:uni:knowledge/version/rules-v1"]["chunks"][0]["chunk_hash"] = "sha2-256:changed"
        R.main()
        self.assertEqual(self.store[rid]["status"], "retired")

    def test_a_section_the_model_refuses_is_skipped_not_retried_forever(self):
        from aos import Permanent
        self.document(eids=("chp_1__sec_1-1", "chp_1__sec_1-2"))
        real = self.model.__call__
        def refuse_first(messages, max_tokens=900):
            if "Clause 0" in messages[0]["content"]:
                raise Permanent("broker POST /v1/complete → 400: prompt too large")
            return real(messages, max_tokens)
        self.cx._caps["complete"] = refuse_first
        R.main()
        self.assertEqual([r["source"]["eid"] for r in self.rules()], ["chp_1__sec_1-2"])
        self.assertEqual(self.store["ds:uni:knowledge/ingest_request/rules"]["status"], "rules_proposed")

    def test_partial_extraction_held_until_approved(self):
        self.document(quality={"status": "partial", "requires_review": True, "failed_pages": [3]})
        R.main()
        self.assertEqual(self.rules(), [])
        self.assertEqual(self.store["ds:uni:knowledge/ingest_request/rules"]["status"], "indexed")   # waits, not lost
        self.store["ds:uni:knowledge/document/rules"]["extraction_quality"]["approved_by"] = "user://uni/mariam"
        R.main()
        self.assertEqual(len(self.rules()), 1)

    def test_reviewed_rule_is_never_overwritten(self):
        self.document()
        R.main()
        (r,) = self.rules()
        r.update(status="approved", approved_by="user://uni/mariam", value=[12])      # a person changed it
        self.store["ds:uni:knowledge/ingest_request/rules"]["status"] = "indexed"
        self.store["ds:uni:knowledge/chunk/rules0"]["chunk_hash"] = "x"               # pretend the section is uncovered
        rv = self.store["ds:uni:knowledge/version/rules-v1"]; rv["chunks"][0]["locator"]["eid"] = "other"
        self.store["ds:uni:knowledge/chunk/rules0"]["chunk_hash"] = rv["chunks"][0]["chunk_hash"]
        r["source"]["eid"] = "gone"; r["source"]["chunk_hash"] = "gone"
        R.main()
        live = self.store[r["id"]]
        self.assertEqual((live["status"], live["value"]), ("approved", [12]))
        self.assertEqual(len(self.rules()), 1)

    def test_rerun_does_not_re_extract_covered_sections(self):
        self.document(eids=("chp_1__sec_1-1", "chp_1__sec_1-2"))
        R.main(); calls = self.model.calls
        self.store["ds:uni:knowledge/ingest_request/rules"]["status"] = "indexed"
        R.main()
        self.assertEqual(self.model.calls, calls)

    def test_relink_moves_only_the_source_pin(self):
        self.document()
        R.main()
        (r,) = self.rules(); r["status"] = "approved"; r["title"] = "Edited by reviewer"
        v = self.store["ds:uni:knowledge/version/rules-v1"]; v["chunks"][0]["chunk_hash"] = "sha2-256:new"
        self.store["ds:uni:knowledge/chunk/rules0"]["chunk_hash"] = "sha2-256:new"
        self.store["ds:uni:knowledge/ingest_request/rules"]["status"] = "indexed"
        R.main()
        live = self.store[r["id"]]
        self.assertEqual((live["source"]["chunk_hash"], live["status"], live["title"]), ("sha2-256:new", "approved", "Edited by reviewer"))

    def test_reads_only_this_documents_sections(self):
        self.document("a"); self.document("b")
        seen = []
        real = self.cx.query
        self.cx.query = lambda s, w=None: (seen.append((s, w)), real(s, w))[1]
        R.main()
        self.assertIn(("knowledge.chunk", {"doc_id": "a"}), seen)
        self.assertNotIn(("knowledge.chunk", None), seen)

    def test_model_unavailable_is_temporary_and_writes_nothing(self):
        self.document(); self.model.fail = True
        with self.assertRaises(Temporary):
            R.main()
        self.assertEqual(self.rules(), [])
        self.assertEqual(self.store["ds:uni:knowledge/ingest_request/rules"]["status"], "indexed")

    def test_non_quantitative_and_malformed_values_are_not_written(self):
        self.model.answer = [dict(RULE, operator=None, value=None), dict(RULE, operator="between", value=[1]), "noise"]
        self.document()
        R.main()
        self.assertEqual(self.rules(), [])

    def test_other_organisations_requests_are_ignored(self):
        self.document("x", tenant="other")
        R.main()
        self.assertEqual(self.rules(), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
