# STP Effluent Monitor

Treatment plants on a map, coloured by whether their outlet meets the effluent standards. Click a plant for inlet,
outlet and online monitoring (OLMS) values per phase and unit.

| Part | What it does |
|---|---|
| `water.treatment_plant` | Where each plant is (STP / WTP / CETP), with a `site_key` that reports join on |
| `water.effluent_report` | One laboratory report: plant, unit, sampling date, phases with inlet / outlet / OLMS values, status, remark |
| `water.effluent_standard` | One source profile from the benchmark register (rule, notification, judicial order, regulator sheet, lab header): limits exactly as published — comparator, basis, unit, level, condition — with authority, instrument, status and citation |
| `drivers/stp-plants` | GeoJSON plant layer (`PLANTS_FILE_ID`) → plants; `NAME_FIELD`, `TYPE_FIELD`, `SITE_KEYS`, `OPERATOR` are config |
| `drivers/effluent-standards` | Benchmark register JSON (`STANDARDS_FILE_ID`) → one standard per profile; no limits in code |
| `drivers/stp-reports` | Report JSON (`REPORT_FILE_ID`) → reports, each referencing the profile the lab printed (`STANDARD_KEY`); warns if the printed limits differ from the register; adds location-less plants for sites missing from the layer |
| `apps/stp-monitor` | The map (Leaflet packaged; basemaps via `/bridge/tile/osm` and `/bridge/tile/esri-imagery`). **Compare with** any register profile: computed compliance with comparators as published, NS = not specified, unmeasured required parameters = insufficient evidence; default = the laboratory's own finding |

## Report JSON contract (also the future daily API's response)

`{meta: {period: "YYYY-MM", issuedOn, issuedBy}, standards: {ph: {min, max}, tss: {max}, …},
sites: [{id, name, reports: [{reportNo, serial, samplingDate, tab, phases: [{label, capacityMGD, sampled, status:
meeting|not_meeting|other, remark, inlet: {ph,tss,bod,cod,og,nh3,po4,fc}, outlet: {…}, olms: {ph,tss,bod,cod,nh3}|null,
olmsNote}]}]}]}`

## Data in `data/`

- `stp-benchmark-register-2026-11-03.json` — 11 source profiles, 149 limits, transcribed from *STP water quality monitoring benchmarks (DPCC, NGT, CPCB, MoEFCC)*, 3 Nov 2026: Schedule VI Part A (34 entries × 4 disposal routes), MoEFCC 2017 STP notification (metro / other), NGT 30 Apr 2019, DPCC sheet, DPCC filing 24 Apr 2024, DPCC lab report header, Delhi High Court 8 Apr 2024.

- `djb-wtp-stp.geojson` — 27 DJB plants (18 STP, 9 WTP), converted from `DJB_WTP_STP_Updated.shp` (WGS84).
- `dpcc-stp-2026-09.json` — the DPCC analysis report of STPs, September 2026 (DPCC/W/STP/26-27/151–180, issued
  6 Oct 2026), as transcribed in the prototype. Checked against the scan for Yamuna Vihar (159, 160) and Chilla (169).
  Note from that check: in the report, Yamuna Vihar Phase I and Phase III show identical OLMS values; and several
  plants sampled on 14 Sept (Chilla, Sen Nursing Home, Delhi Gate, Kondli Phase IV) show OLMS TSS 21–30 with COD
  6–9 — possibly TSS and COD transposed in the OLMS feed. Values are kept as printed; the status is the laboratory's
  (grab sample), and the app says so.

## Test

`python3 solutions/stp-effluent-monitor/test_stp.py` runs both drivers on the data above and validates every record
against the three definitions in `schemas/`.
