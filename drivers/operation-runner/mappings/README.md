# Operation Runner — mappings for the simulated systems (ADR-0161 S5)

`build_simulated.py` is the ONE source; it writes:

| File | What | Where it goes | Changes per environment? |
|---|---|---|---|
| `catalogue.json` | 57 shared operations (`integration.operation`, platform steward) — what each operation *means*, catalogue field names | platform manifest (the owner runs it) | no |
| `bindings.json` | operation → system name (`integration.binding`) | the organisation's configuration package | no |
| `simulated-systems.json` | how to reach and talk to each system (the runner's `MAPPING_JSON`) | Settings → Components, per environment (never packaged, ADR-0158 rule 3) | **yes** |

Staging and development use `simulated-systems.json`. Production uses a mapping for the **real** systems under the
same system names — same catalogue, same bindings, same processes, same runner. Prove a real system's mapping with
`test_conformance_s5.py` pointed at it.

The simulators deliberately use their own vendor formats (field names, codes, dates, units, envelopes, paging, error
bodies) so every mapping exercises translation; `python3 build_simulated.py` after any change, then the suite.
