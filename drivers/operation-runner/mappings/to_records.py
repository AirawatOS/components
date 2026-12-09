#!/usr/bin/env python3
"""ADR-0161 A2.1 — turn an Operation Runner mapping (MAPPING_JSON: {"systems": [...]}) into the organisation's records:
one integration.system per system (address, key name, errors, paging, refusals) and, for each binding, the translation
of the system operation it names. The Operation Runner 0.4.0 reads these records; MAPPING_JSON stays the fallback.

  python3 to_records.py simulated-systems.dev.json bindings.json university-dev > records.dev.json

Output: {"systems": [record, ...], "bindings": [binding with "translation", ...], "unmatched": [...]}. Record ids are
left for the writer (ds:<tenant>:integration/system/<name>, ds:<tenant>:integration/binding/<operation>)."""
import json, sys

SYSTEM_KEYS = ("source_url", "secret", "errors", "paging", "refusals")


def records_from_mapping(mapping, bindings):
    maps = mapping.get("systems") if isinstance(mapping, dict) and "systems" in mapping else (
        mapping if isinstance(mapping, list) else [mapping])
    systems, ops = [], {}
    for m in maps:
        systems.append(dict({k: m[k] for k in SYSTEM_KEYS if k in m}, schema="integration.system", name=m["system"],
                            status="active"))
        ops[m["system"]] = m.get("operations") or {}
    out, unmatched = [], []
    for b in bindings:
        t = (ops.get(b.get("system")) or {}).get(b.get("system_operation"))
        if t is None:
            unmatched.append(b.get("operation")); out.append(dict(b)); continue
        out.append(dict(b, translation=t))
    return {"systems": systems, "bindings": out, "unmatched": unmatched}


if __name__ == "__main__":
    mapping = json.load(open(sys.argv[1]))
    binds = json.load(open(sys.argv[2]))
    binds = binds.get("bindings", binds) if isinstance(binds, dict) else binds
    print(json.dumps(records_from_mapping(mapping, binds), indent=1, ensure_ascii=False))
