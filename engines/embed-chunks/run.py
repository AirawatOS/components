#!/usr/bin/env python3
"""embed-chunks engine: knowledge.chunk[] -> knowledge.embedding[] via the broker embedding capability.

Confined. It batches the chunk texts through /v1/embed (the model is broker-side + metered, and its NAME
ships back so the stored vector records exactly what produced them), then writes one knowledge.embedding
per chunk keyed by (chunk_hash, model). Idempotent: chunks already embedded with the current model are
skipped. These vectors are the substrate for dense retrieval; brute-force cosine suffices at this scale.
"""
import json, os, urllib.request
API = os.environ.get("AIRAWAT_API", "http://localhost:8080")
TOKEN = os.environ["RUN_TOKEN"]
T = (os.environ.get("WRITE_TENANT") or os.environ.get("TENANT") or "").strip()


def _run_tenant():
    """0.1.2: the run's organisation from the broker (/v1/context) when the environment does not name it (a Studio
    sandbox Test) — never a default organisation."""
    try:
        req = urllib.request.Request(API + "/v1/context", headers={"X-Run-Token": TOKEN})
        return (json.loads(urllib.request.urlopen(req, timeout=15).read() or b"{}").get("tenant") or "").strip()
    except Exception:
        return ""
_MINE = lambda rows: [r for r in rows if str((r.get("object") or r).get("id", "")).startswith("ds:%s:" % T)]

def _call(path, body, timeout=60):
    # Retry transient broker/filestore errors (5xx / connection); 4xx raise immediately.
    import time as _t
    for _a in range(4):
        req = urllib.request.Request(API + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-Run-Token": TOKEN}, method="POST")
        try:
            return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
        except urllib.error.HTTPError as e:
            if e.code >= 500 and _a < 3:
                _t.sleep(1.5 * (_a + 1)); continue
            raise
        except urllib.error.URLError:
            if _a < 3:
                _t.sleep(1.5 * (_a + 1)); continue
            raise

def _text_from_store(chash):
    """0.1.3: a section's text from the content-addressed file store (doc-chunk-version stores it under its hash)."""
    if not chash:
        return ""
    try:
        import base64 as _b64
        got = _call("/v1/file/get", {"id": chash}, timeout=60)
        return _b64.b64decode(got.get("content_b64") or "").decode("utf-8", "replace").strip()
    except Exception:
        return ""


def main():
    global T
    T = T or _run_tenant()
    if not T:
        print("FAIL: no run tenant (WRITE_TENANT / TENANT, or the broker's /v1/context) — refusing to write."); return 1
    chunks = [r.get("object") or r for r in _MINE(_call("/v1/query", {"scope": "knowledge.chunk", "limit": 20000}).get("results", []))]
    if not chunks:
        print("no knowledge.chunk to embed."); return 0
    have = {(e.get("chunk_hash"), e.get("model")) for e in
            (r.get("object") or r for r in _MINE(_call("/v1/query", {"scope": "knowledge.embedding", "limit": 50000}).get("results", [])))}
    # 0.1.2: what counts as "embedded" is an embedding from the CURRENT model. A one-text probe asks the gateway which
    # model that is; any section without a vector from it (e.g. one embedded by a lexical fallback during an outage) is
    # embedded again, so nothing stays invisible to search. A fallback model is never stored.
    probe = _call("/v1/embed", {"texts": ["probe"], "kind": "doc"}, timeout=120)
    current = probe.get("model") or ""
    if not current or current.startswith("bow-hash"):
        print(f"FAIL: the embedding model is unavailable (got '{current or 'nothing'}') — not writing fallback vectors; retry later.")
        return 1
    todo = [c for c in chunks if (c.get("chunk_hash"), current) not in have]   # missing a vector from the current model
    stale = sum(1 for c in todo if any(h == c.get("chunk_hash") for (h, _m) in have))
    if not todo:
        print(f"all {len(chunks)} chunk(s) already embedded with '{current}'."); return 0
    if stale:
        print(f"re-embedding {stale} chunk(s) that only had a vector from another model (not searchable with '{current}').")
    # 0.1.3: a section record without its text (older sectioning kept the text only in the file store, under the
    # section's hash) is read back from there; one that still has no text is skipped and reported — a missing text
    # made the model refuse the whole batch, and the run stopped, so no section of the organisation was embedded.
    no_text = []
    for c in todo:
        if not isinstance(c.get("text"), str) or not c["text"].strip():
            c["text"] = _text_from_store(c.get("chunk_hash"))
            if not c["text"]:
                no_text.append(c.get("chunk_hash"))
    if no_text:
        print(f"skipping {len(no_text)} section(s) with no text in the record or the file store: "
              + ", ".join(str(h)[:22] for h in no_text[:5]) + (" …" if len(no_text) > 5 else ""))
        todo = [c for c in todo if c.get("chunk_hash") not in set(no_text)]
        if not todo:
            return 0
    # Embed in SMALL BATCHES — a single /v1/embed call with hundreds of chunks overwhelms the gateway (a large
    # document has 500+ chunks). Batching keeps each request small and lets a big doc embed reliably.
    BATCH = int(os.environ.get("EMBED_BATCH", "32"))
    model = dim = None; n = 0
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        try:
            res = _call("/v1/embed", {"texts": [c["text"] for c in batch], "kind": "doc"}, timeout=120)
            pairs = list(zip(batch, res["vectors"]))
        except urllib.error.HTTPError as e:
            # 0.1.3: the batch was refused — embed its sections one at a time so one bad section cannot block the rest
            print(f"  batch refused ({e.code}) — embedding its {len(batch)} section(s) one at a time", flush=True)
            pairs = []; res = {"model": current, "dim": dim}
            for c in batch:
                try:
                    r1 = _call("/v1/embed", {"texts": [c["text"]], "kind": "doc"}, timeout=120)
                    if r1.get("model") != current:
                        print(f"FAIL: the gateway answered with '{r1.get('model')}' instead of '{current}' — stopping; retry later.")
                        return 1
                    res["dim"] = r1["dim"]; pairs.append((c, r1["vectors"][0]))
                except urllib.error.HTTPError as e1:
                    print(f"  skipped section {str(c.get('chunk_hash'))[:22]} ({len(c['text'])} chars): refused ({e1.code})")
        model, dim = res["model"], res["dim"]
        if model != current:                                 # 0.1.2: the model changed mid-run (or a fallback answered)
            print(f"FAIL: the gateway answered with '{model}' instead of '{current}' — stopping; retry later.")
            return 1
        for c, vec in pairs:
            if (c["chunk_hash"], model) in have:
                continue
            eid = f"ds:{T}:knowledge/embedding/{c['chunk_hash'].split(':')[1][:16]}-{model}"
            _call("/v1/write", {"scope": "knowledge.embedding", "id": eid, "object": {
                "schema": "knowledge.embedding", "id": eid, "chunk_hash": c["chunk_hash"], "doc_id": c.get("doc_id"),
                "model": model, "dim": dim, "vector": vec, "tenant": T}})
            n += 1
        print(f"  embedded {min(i + BATCH, len(todo))}/{len(todo)} …", flush=True)
    print(f"embedded {n} new chunk(s) with model '{model}' (dim {dim}) in batches of {BATCH}.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
