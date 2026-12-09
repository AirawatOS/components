#!/usr/bin/env python3
"""ADR-0161 A2.1 — turn an Operation Runner mapping (MAPPING_JSON: {"systems": [...]}) into the organisation's records:
one integration.system per system: address, key name, errors, paging, refusals, and each system operation's
translation. The Operation Runner 0.4.0 reads these records; MAPPING_JSON stays the fallback.

  python3 to_records.py simulated-systems.dev.json > systems.dev.json

Output: [integration.system record, ...]; the writer gives each its id, ds:<tenant>:integration/system/<name>."""
import json, sys

SYSTEM_KEYS = ("source_url", "secret", "errors", "paging", "refusals")


def records_from_mapping(mapping):
    """{"systems": [mapping, ...]} → [integration.system record, ...] (ids left to the writer). Bindings are not
    touched: they say WHICH system performs a catalogue operation and travel with the organisation's package; the
    system record says HOW that system is reached and spoken to, and is set per environment."""
    maps = mapping.get("systems") if isinstance(mapping, dict) and "systems" in mapping else (
        mapping if isinstance(mapping, list) else [mapping])
    return [dict({k: m[k] for k in SYSTEM_KEYS if k in m}, schema="integration.system", name=m["system"],
                 status="active", operations=m.get("operations") or {}) for m in maps]


if __name__ == "__main__":
    print(json.dumps(records_from_mapping(json.load(open(sys.argv[1]))), indent=1, ensure_ascii=False))
