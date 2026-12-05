#!/usr/bin/env python3
"""embed-chunks engine: knowledge.chunk[] -> knowledge.embedding[] via the platform's embedding model.

Confined. It batches the chunk texts through the embedding model (broker-side + metered; its NAME ships back so each
stored vector records exactly what produced it), then writes one knowledge.embedding per chunk keyed by
(chunk_hash, model). Idempotent: chunks already embedded with the current model are skipped; a fallback model's
vectors are never stored, and sections that only have a vector from another model are embedded again.

0.2.0 (standard step 1, ADR-0162): all platform I/O through the aos SDK — fully paged reads (the 20,000-chunk and
50,000-embedding caps silently left sections unsearchable / re-embedded), only the current model's embeddings are
read, provenance on every vector, Temporary (retry next run) vs Permanent outcomes. Embedding ids are unchanged.
"""
import os

from aos import driver, ctx, Permanent, Temporary, Reject

BATCH = int(os.environ.get("EMBED_BATCH", "32"))


def _mine(rows):
    return [r for r in rows if str(r.get("id", "")).startswith("ds:%s:" % ctx.tenant)]


def _text_from_store(chash):
    """A section's text from the content-addressed file store (doc-chunk-version stores it under its hash)."""
    if not chash:
        return ""
    try:
        return (ctx.file.get(chash) or b"").decode("utf-8", "replace").strip()
    except Reject:
        return ""


def _embed(texts):
    r = ctx.embed(texts, kind="doc")
    return r.get("model") or "", r.get("dim"), r.get("vectors") or []


def plan(chunks, have, current):
    """Which chunks need a vector from `current`; how many only had another model's vector."""
    todo = [c for c in chunks if (c.get("chunk_hash"), current) not in have]
    other = {h for (h, _m) in have}
    return todo, sum(1 for c in todo if c.get("chunk_hash") in other)


@driver.main
def main():
    if not ctx.tenant:
        raise Permanent("no organisation for this run (the broker's /v1/context) — refusing to write")
    chunks = _mine(ctx.query("knowledge.chunk"))
    if not chunks:
        print("no knowledge.chunk to embed."); return 0
    current, dim, _ = _embed(["probe"])                       # which model is current right now
    if not current or current.startswith("bow-hash"):
        raise Temporary("the embedding model is unavailable (got %r) — not writing fallback vectors" % (current or "nothing"))
    # No filter on purpose: an unfiltered query takes the kernel's database fast path; a filtered one loads every
    # stored vector into the kernel for each page. (Platform gap: filter push-down + field selection in /v1/query.)
    have = {(e.get("chunk_hash"), e.get("model")) for e in _mine(ctx.query("knowledge.embedding"))}
    todo, stale = plan(chunks, have, current)
    if not todo:
        print("all %d chunk(s) already embedded with %r." % (len(chunks), current)); return 0
    if stale:
        print("re-embedding %d chunk(s) that only had a vector from another model." % stale)

    no_text = []                                              # text in the record, else from the file store
    for c in todo:
        if not isinstance(c.get("text"), str) or not c["text"].strip():
            c["text"] = _text_from_store(c.get("chunk_hash"))
            if not c["text"]:
                no_text.append(c.get("chunk_hash"))
    if no_text:
        print("skipping %d section(s) with no text in the record or the file store: %s%s" % (
            len(no_text), ", ".join(str(h)[:22] for h in no_text[:5]), " …" if len(no_text) > 5 else ""))
        todo = [c for c in todo if c.get("chunk_hash") not in set(no_text)]
    prov, n, refused = ctx.component.provenance(), 0, 0
    for i in range(0, len(todo), BATCH):                      # small batches — a 500-section document overwhelms one call
        batch = todo[i:i + BATCH]
        try:
            model, dim, vecs = _embed([c["text"] for c in batch])
            pairs = list(zip(batch, vecs))
        except Temporary:                                     # outage (timeouts / 5xx after retries): stop, retry next run
            raise
        except Reject as e:                                   # refused batch → one at a time, so one bad section can't block the rest
            print("  batch refused (%s) — embedding its %d section(s) one at a time" % (str(e)[:80], len(batch)), flush=True)
            pairs, model = [], current
            for c in batch:
                try:
                    m1, dim, v1 = _embed([c["text"]])
                except Temporary:
                    raise
                except Reject as e1:
                    refused += 1
                    print("  skipped section %s (%d chars): %s" % (str(c.get("chunk_hash"))[:22], len(c["text"]), str(e1)[:80]))
                    continue
                if m1 != current:
                    raise Temporary("the gateway answered with %r instead of %r — retry later" % (m1, current))
                pairs.append((c, v1[0]))
        if model != current:                                  # model changed mid-run, or a fallback answered
            raise Temporary("the gateway answered with %r instead of %r — retry later" % (model, current))
        rows = [{"schema": "knowledge.embedding",
                 "id": "ds:%s:knowledge/embedding/%s-%s" % (ctx.tenant, c["chunk_hash"].split(":")[1][:16], model),
                 "chunk_hash": c["chunk_hash"], "doc_id": c.get("doc_id"), "model": model, "dim": dim, "vector": vec,
                 "tenant": ctx.tenant, "produced_by": prov} for c, vec in pairs]
        if rows:
            ctx.write_many(rows)                              # one batch write per embedding batch
        n += len(rows)
        print("  embedded %d/%d …" % (min(i + BATCH, len(todo)), len(todo)), flush=True)
    print("%s %s · embedded %d new chunk(s) with %r (dim %s); %d refused, %d without text." % (
        ctx.component.id, ctx.component.version, n, current, dim, refused, len(no_text)))
    return 0


if __name__ == "__main__":
    raise SystemExit(driver.run())
