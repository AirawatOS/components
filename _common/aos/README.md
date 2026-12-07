# aos — the Airawat build SDK (P1 prototype)

One authoring model for every component kind. Unifies the two runtimes that exist today
(in-process `HANDLERS` engines + headless `main()` drivers) behind a single `ctx` object
and decorators, so the developer writes logic while the SDK owns broker transport, the
`(result, err)` convention, `HANDLERS` assembly, and reads/writes tracking → derived meta.

```python
from aos import engine, ctx

@engine.verb("assess-effectiveness", implements="intelligence.assess_effectiveness@0.1.0")
def assess(body):
    decs = ctx.facts("governance.decision").where(lambda d: d.get("outcome") == "approved")
    ...
    return ctx.write(obj)          # obj | (result, err) | raise aos.Reject(...)

HANDLERS = engine.handlers()       # app_host finds this unchanged
```

## Asking a system of record — `ctx.operation` (0.1.0a5, ADR-0161)

Name a **catalogue operation**, never a system. The organisation's binding picks the system, the Operation Runner
translates the request into that system's format, sends it through the broker (its key injected there, never seen by
you), retries only what is temporary and records the outcome in catalogue terms.

```python
from aos import driver, ctx

@driver.main
def run():
    for award in ctx.query("education.scholarship_award", {"status": "approved"}):
        op = ctx.operation("finance.commit_budget",
                           body={"cost_centre": "CC-7100", "amount": award["amount"], "reference": award["award_no"]},
                           key=award["award_no"])   # ALWAYS a key for a change: same key → the same request, never a 2nd
        op.refresh()                                # the runner works on its schedule: look again next run
        if op.ok:
            ctx.update(award["id"], status="funded", commitment_id=op.result["commitment_id"])
        elif op.finished:                           # rejected (refused) or failed (gave up)
            ctx.route_to("finance.officer", "Budget not committed for %s" % award["award_no"], body=op.reason)
        # pending / waiting: nothing to do — the next run looks again (the key keeps it ONE request)
```

- **Key.** The request id — and the idempotency key the system receives — is a hash of the exact operation name +
  key, so a retry or re-run returns the same request. Without a key every call files a NEW request: fine for a read,
  wrong for a change in a driver that runs again. Two workers using the same key at the same instant can both write
  the request (no create-if-absent in the kernel yet); the system still receives one idempotency key, so it acts once.
- **`op.raise_for_outcome()`** returns the result when done, raises `Permanent` when refused or failed, `Temporary`
  while not finished. A `failed` request (it gave up after temporary failures) is re-filed only on purpose:
  `ctx.operation(..., key=…, retry_failed=True)`; a `rejected` one never — fix the request.

| `op.status` | meaning |
|---|---|
| `pending` / `sent` | filed; the runner has not finished it |
| `waiting` | the system accepted it and finishes it later (the runner checks back) |
| `done` | `op.result` is the answer, in catalogue field names |
| `rejected` | refused — `op.outcome` is `invalid`, `not_permitted`, `not_found` or `conflict`; `op.reason` says why |
| `failed` | gave up after temporary failures, or the platform refused the call |

The component's `scopes` need `write` + `read` on `integration.operation_request` (derived: the SDK records them).
The operations a component asks for are observed in `aos.OPERATIONS`. Offline tests answer like the runner:
`Ctx.in_memory(operations={"finance.get_budget": {"status": "done", "result": {...}}})` or a callable
`(operation, params, body) → {status, result, outcome, reason}`; without it a request stays `pending`.
Self-test: `selftest_operation.py`.

## What P1 proves (see the design proposal + harness)
- **Behavioural equivalence** — `components/engines/effectiveness-engine-aos/` is a
  faithful rewrite of the hand-written `effectiveness-engine`; identical output on the
  same inputs (`improved / −88.7% / 7.003→0.79`).
- **Derived meta** — `aos.meta.derive()` produces `implements/verbs/reads/writes/scopes`
  from the code (the decorator + the schemas the SDK saw); `aos.meta.validate()` is the
  single canonical gate (`aos check`), replacing the ≥3 divergent parsers in the tree.
- **No plumbing** — no ctx-dict, no `(result,err)` boilerplate, no manual `HANDLERS`,
  no hand-written `reads`/`writes`/`scopes`.

## Run the equivalence + meta harness
```
python3 <repo>/.../harness_aos.py     # (prototype harness; prints the equivalence + derived meta)
```

## Status / not-yet-P1
- `Ctx.from_broker` (headless transport) is implemented but exercised only lightly;
  the equivalence harness drives the in-process `from_host` path.
- Typed spine sugar (`ctx.recommend/open_case/route_to/decide`) and the `aos` CLI
  (`new/check/test/deploy/publish`) are the next P1/P2 increments.
- Packaging/on-path delivery of `aos` to components at runtime is a P2 concern
  (vendor into the bundle, or put `_common` on the engine load path).
