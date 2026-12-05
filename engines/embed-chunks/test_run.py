"""embed-chunks 0.2.0 — offline tests against the aos SDK's in-memory platform. Run: PYTHONPATH=../../_common python test_run.py"""
import os, sys, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.argv[0] = os.path.join(HERE, "run.py")
import aos                                                  # noqa: E402
from aos import Ctx, Reject, Temporary                      # noqa: E402
import run as R                                             # noqa: E402

T = "uni"


class Gateway:
    """A fake embedding model: answers with `model`; refuses any batch that contains a text in `refuse`."""
    def __init__(self, model="bge-m3", refuse=()):
        self.model, self.refuse, self.calls = model, set(refuse), []

    def __call__(self, texts, kind="query"):
        self.calls.append(list(texts))
        if self.refuse & set(texts):
            raise Reject("broker POST /v1/embed → 400: too long")
        return {"model": self.model, "dim": 2, "vectors": [[float(len(t)), 1.0] for t in texts]}


class Tests(unittest.TestCase):
    def setUp(self):
        self.store = {}
        self.cx = Ctx.in_memory(self.store, tenant=T)
        self.gw = Gateway(); self.cx._caps["embed"] = self.gw
        self.tok = aos._current.set(self.cx)

    def tearDown(self):
        aos._current.reset(self.tok)

    def chunk(self, h, text="some text", tenant=T):
        cid = "ds:%s:knowledge/chunk/%s" % (tenant, h)
        self.store[cid] = {"schema": "knowledge.chunk", "id": cid, "chunk_hash": "sha2-256:" + h * 4, "doc_id": "d", "text": text}

    def embeddings(self):
        return [o for o in self.store.values() if o.get("schema") == "knowledge.embedding"]

    def test_embeds_each_chunk_once_with_provenance(self):
        for h in "abc":
            self.chunk(h)
        R.main(); R.main()
        e = self.embeddings()
        self.assertEqual(len(e), 3)
        self.assertEqual(e[0]["produced_by"], {"component": "ds:airawatdeveloper:engine/embed-chunks", "version": "0.2.0"})
        self.assertEqual(len(self.gw.calls), 1 + 1 + 1)      # probe + one batch, then probe only

    def test_more_chunks_than_a_batch_all_embedded(self):
        R.BATCH = 4
        for i in range(10):
            self.chunk("%02d" % i, "text %d" % i)
        R.main()
        self.assertEqual(len(self.embeddings()), 10)

    def test_new_model_re_embeds_and_never_stores_a_fallback(self):
        self.chunk("a"); R.main()
        self.gw.model = "bow-hash-256"                       # outage: a lexical fallback answers
        with self.assertRaises(Temporary):
            R.main()
        self.assertEqual({e["model"] for e in self.embeddings()}, {"bge-m3"})
        self.gw.model = "bge-m4"                             # a new current model
        R.main()
        self.assertEqual({e["model"] for e in self.embeddings()}, {"bge-m3", "bge-m4"})

    def test_one_refused_section_does_not_block_the_batch(self):
        self.chunk("a", "fine"); self.chunk("b", "TOO LONG"); self.chunk("c", "also fine")
        self.gw.refuse = {"TOO LONG"}
        R.main()
        self.assertEqual(sorted(e["chunk_hash"][9:10] for e in self.embeddings()), ["a", "c"])

    def test_an_outage_stops_the_run_and_is_not_counted_as_refusals(self):
        for h in "abc":
            self.chunk(h)
        probe = [True]
        def outage(texts, kind="query"):
            if probe:
                probe.pop(); return {"model": "bge-m3", "dim": 2, "vectors": [[1.0, 1.0]]}
            raise Temporary("broker POST /v1/embed failed: TimeoutError")
        self.cx._caps["embed"] = outage
        with self.assertRaises(Temporary):
            R.main()
        self.assertEqual(self.embeddings(), [])

    def test_vectors_are_written_in_batches(self):
        R.BATCH = 4
        for i in range(8):
            self.chunk("%02d" % i, "t%d" % i)
        writes = []
        real = self.cx._kbatch
        self.cx._kbatch = lambda entries, asserted_at=None: (writes.append(len(entries)), real(entries, asserted_at))[1]
        R.main()
        self.assertEqual(writes, [4, 4])

    def test_text_from_the_file_store_or_skipped(self):
        h = self.cx.file.put(b"stored text")
        self.store["ds:uni:knowledge/chunk/s"] = {"schema": "knowledge.chunk", "id": "ds:uni:knowledge/chunk/s", "chunk_hash": h, "doc_id": "d"}
        self.store["ds:uni:knowledge/chunk/n"] = {"schema": "knowledge.chunk", "id": "ds:uni:knowledge/chunk/n", "chunk_hash": "sha2-256:" + "9" * 64, "doc_id": "d"}
        R.main()
        self.assertEqual([e["chunk_hash"] for e in self.embeddings()], [h])

    def test_other_organisations_chunks_are_ignored(self):
        self.chunk("a"); self.chunk("z", tenant="other")
        R.main()
        self.assertEqual(len(self.embeddings()), 1)

    def test_embeddings_query_uses_the_kernels_fast_path(self):
        self.chunk("a"); R.main()
        seen = []
        real = self.cx.query
        self.cx.query = lambda s, w=None: (seen.append((s, w)), real(s, w))[1]
        R.main()
        self.assertIn(("knowledge.embedding", None), seen)        # unfiltered → database fast path


if __name__ == "__main__":
    unittest.main(verbosity=1)
