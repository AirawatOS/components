/* STP Monitor (AirawatOS app)
 * Data flow: DataService (governed records via AOS.query) -> render() -> map markers, list, popups.
 * Records: water.treatment_plant (where), water.effluent_report (one per laboratory report), water.effluent_standard
 * (the limits). Loaded by the stp-plants and stp-reports drivers; a daily API later feeds the same records.
 * Basemaps come through the host's tile proxy (/bridge/tile/<source>/...), so the app never calls the internet itself.
 */
const PERIOD_FMT = (p) => { const [y, m] = String(p).split('-'); return new Date(Number(y), Number(m) - 1, 1).toLocaleDateString('en-IN', { month: 'long', year: 'numeric' }); };

/* ---------- data layer ---------- */
const DataService = {
  async load() {
    const [plants, reports, standards] = await Promise.all([
      AOS.query('water.treatment_plant', { limit: 5000 }),
      AOS.query('water.effluent_report', { limit: 20000 }),
      AOS.query('water.effluent_standard', { limit: 50 }),
    ]);
    const periods = [...new Set(reports.map((r) => r.period).filter(Boolean))].sort().reverse();
    return { plants, reports, standards, periods };
  },
  locations(plants) {
    return plants.filter((p) => p.location && typeof p.location.lat === 'number')
      .map((p) => ({ name: p.name, type: p.plant_type, lat: p.location.lat, lon: p.location.lon, siteId: p.plant_type === 'STP' ? p.site_key : null }));
  },
  readings(data, period) {
    const reps = data.reports.filter((r) => r.period === period);
    const plantName = new Map(data.plants.map((p) => [p.id, p.name]));
    const sites = new Map();
    reps.sort((a, b) => (a.serial || 0) - (b.serial || 0)).forEach((r) => {
      const key = r.site_key || r.plant;
      if (!sites.has(key)) sites.set(key, { id: key, name: plantName.get(r.plant) || key, reports: [] });
      sites.get(key).reports.push({
        reportNo: r.report_no, serial: r.serial, samplingDate: r.sampling_date, tab: r.unit,
        phases: (r.phases || []).map((p) => ({ label: p.label, capacityMGD: p.capacity_mgd, sampled: p.sampled, status: p.status,
          remark: p.remark, inlet: p.inlet || {}, outlet: p.outlet || {}, olms: p.olms || null, olmsNote: p.olms_note })),
      });
    });
    const labStandard = data.standards.find((s) => reps.some((r) => r.standard === s.id)) || null;   // the profile the laboratory printed
    const issued = reps.map((r) => r.issued_on).filter(Boolean).sort().pop();
    return {
      meta: { period, periodLabel: PERIOD_FMT(period), issuedOn: issued, issuedBy: (reps.find((r) => r.issued_by) || {}).issued_by || '' },
      labStandard, sites: [...sites.values()],
    };
  },
};

/* ---------- constants ---------- */
const PARAMS = [
  { k: 'ph',  label: 'pH',                 unit: '' },
  { k: 'tss', label: 'TSS',                unit: 'mg/L' },
  { k: 'bod', label: 'BOD',                unit: 'mg/L' },
  { k: 'cod', label: 'COD',                unit: 'mg/L' },
  { k: 'og',  label: 'Oil & grease',       unit: 'mg/L' },
  { k: 'nh3', label: 'Ammoniacal nitrogen',unit: 'mg/L' },
  { k: 'po4', label: 'Dissolved phosphate as P', unit: 'mg/L' },
  { k: 'fc',  label: 'Fecal coliform',     unit: 'MPN/100 ml' },
];
const STATUS = {
  green:  { label: 'Meeting standards',     short: 'Meeting' },
  red:    { label: 'Not meeting standards', short: 'Not meeting' },
  orange: { label: 'Other',                 short: 'Other' },
};
const RANK = { green: 0, orange: 1, red: 2 };
const FROM_API = { meeting: 'green', not_meeting: 'red', other: 'orange' };

/* ---------- helpers ---------- */
const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const fmtDate = (iso) => new Date(iso + 'T00:00:00').toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' });
const fmtNum = (v) => (v === null || v === undefined ? '–' : Number(v).toLocaleString('en-IN', { maximumFractionDigits: 2 }));
const capNum = (c) => (typeof c === 'number' ? c : String(c).split(/[^0-9.]+/).filter(Boolean).reduce((a, b) => a + Number(b), 0));

/* ---------- benchmarks (from the governed register, water.effluent_standard) ----------
 * CMP = the profile being compared against; null = show the LABORATORY'S OWN FINDING (the report's status).
 * Comparators are applied as published: lt '<' (equal fails), le '≤', max (no comparator printed; a maximum), range.
 * Conditional limits (e.g. ponds/lakes) and 'desirable' levels are shown but do not decide pass/fail.
 * A parameter the profile requires but the report did not measure is insufficient evidence, never compliance. */
let CMP = null;
let LIMITS = {};
const CMP_SIGN = { lt: '<', le: '≤', max: 'max', range: '', text: '' };
function setProfile(std) {
  LIMITS = {};
  ((std && std.limits) || []).forEach((l) => { (LIMITS[l.parameter] = LIMITS[l.parameter] || []).push(l); });
}
const decisive = (k) => (LIMITS[k] || []).find((l) => !l.condition && l.level !== 'desirable' && l.comparator !== 'text');
function fails(l, v) {
  if (l.comparator === 'range') return v < l.min || v > l.max;
  if (l.comparator === 'lt') return v >= l.max;
  return v > l.max;
}
function exceeds(k, v) {
  if (v === null || v === undefined) return false;
  const l = decisive(k);
  return !!l && fails(l, v);
}
function computedPhase(p) {
  if (!p.sampled) return 'orange';
  let worst = 'green';
  Object.keys(LIMITS).forEach((k) => {
    const l = decisive(k); if (!l) return;
    const v = p.outlet ? p.outlet[k] : null;
    if (v === null || v === undefined) { if (worst === 'green') worst = 'orange'; return; }
    if (fails(l, v)) worst = 'red';
  });
  return worst;
}
const notMeasured = (p) => Object.keys(LIMITS).filter((k) => decisive(k) && !PARAMS.some((m) => m.k === k) && !(p.outlet && p.outlet[k] != null))
  .map((k) => LIMITS[k][0].label || k);
const phaseStatus = (p) => (CMP ? computedPhase(p) : (FROM_API[p.status] || 'orange'));
const statusText = (k, long) => (k === 'orange' && CMP ? (long ? 'Insufficient evidence' : 'Insufficient') : (long ? STATUS[k].label : STATUS[k].short));
const siteStatus = (site) => {
  let worst = 'green';
  site.reports.forEach((r) => r.phases.forEach((p) => { const s = phaseStatus(p); if (RANK[s] > RANK[worst]) worst = s; }));
  return worst;
};
const siteCapacity = (site) => site.reports.reduce((a, r) => a + r.phases.reduce((b, p) => b + capNum(p.capacityMGD), 0), 0);

/* ---------- popup HTML ---------- */
function limitText(k) {
  const ls = LIMITS[k];
  if (!ls || !ls.length) return '<span class="ns" title="Not specified in this profile (not zero)">NS</span>';
  return ls.map((l) => {
    let t = l.comparator === 'range' ? `${fmtNum(l.min)}–${fmtNum(l.max)}`
      : l.comparator === 'text' ? esc(l.text) : `${CMP_SIGN[l.comparator]} ${fmtNum(l.max)}`;
    if (l.level === 'desirable') t += ' <small>desirable</small>';
    if (l.condition) t += ` <small>${esc(l.condition)}</small>`;
    if (l.basis) t += `<small>${esc(l.basis)}</small>`;
    return t;
  }).join('<br>');
}
function valueCell(k, v, kind) {
  if (v === null || v === undefined) return '<td class="na">–</td>';
  if (kind === 'inlet') return `<td>${fmtNum(v)}</td>`;
  const bad = exceeds(k, v);
  return `<td class="${bad ? 'bad' : 'ok'} ${kind}">${fmtNum(v)}</td>`;
}
function phaseHTML(p) {
  const st = phaseStatus(p);
  let h = `<section class="phase s-${st}"><div class="phase-h"><b>${esc(p.label)}</b><span class="cap">${esc(p.capacityMGD)} MGD</span><span class="pill s-${st}">${statusText(st)}</span></div>`;
  if (!p.sampled) return h + `<p class="remark s-orange">${esc(p.remark)}</p></section>`;
  h += `<div class="tbl-wrap"><table class="params"><thead><tr><th>Parameter</th><th>Limit</th><th>Inlet</th><th>Outlet</th><th>OLMS</th></tr></thead><tbody>`;
  PARAMS.forEach((m) => {
    const ol = p.olms ? p.olms[m.k] : null;
    h += `<tr><td class="pn">${m.label}${m.unit ? `<small>${m.unit}</small>` : ''}</td><td class="lim">${limitText(m.k)}</td>${valueCell(m.k, p.inlet[m.k], 'inlet')}${valueCell(m.k, p.outlet[m.k], 'out')}${valueCell(m.k, ol, 'olms')}</tr>`;
  });
  h += `</tbody></table></div>`;
  const nm = CMP ? notMeasured(p) : [];
  if (nm.length) h += `<p class="note">Required by this profile but not measured in the report: ${esc(nm.join(', '))} — insufficient evidence.</p>`;
  h += `<p class="remark s-${FROM_API[p.status] || 'orange'}">${CMP ? 'Laboratory remark: ' : ''}${esc(p.remark)}</p>`;
  if (p.olmsNote) h += `<p class="note">${esc(p.olmsNote)}</p>`;
  return h + '</section>';
}
function siteHTML(site, readings) {
  const st = siteStatus(site);
  const multi = site.reports.length > 1;
  let h = `<div class="pp"><div class="pp-head"><h3 id="modalTitle">${esc(site.name)}</h3>
    <p class="pp-meta"><span class="pill s-${st}">${statusText(st, true)}</span>&nbsp; ${esc(readings.meta.periodLabel)} · ${siteCapacity(site)} MGD installed</p></div><div class="pp-body">`;
  if (multi) {
    h += `<div class="tabs" role="tablist">` + site.reports.map((r, i) => {
      const rs = r.phases.reduce((w, p) => (RANK[phaseStatus(p)] > RANK[w] ? phaseStatus(p) : w), 'green');
      return `<button type="button" class="tab" role="tab" data-i="${i}" aria-selected="${i === 0}"><i class="dot s-${rs}"></i>${esc(r.tab)}</button>`;
    }).join('') + `</div>`;
  }
  site.reports.forEach((r, i) => {
    h += `<div class="panel" data-i="${i}" ${multi && i > 0 ? 'hidden' : ''}>
      <p class="panel-meta">Sampled ${fmtDate(r.samplingDate)} · Report ${esc(r.reportNo)}</p>${r.phases.map(phaseHTML).join('')}</div>`;
  });
  const lab = readings.labStandard;
  h += CMP
    ? `</div><p class="pp-foot"><b>Compared with ${esc(CMP.name)}</b>${CMP.instrument ? ` (${esc(CMP.instrument)})` : ''}. Computed here, not the laboratory's finding. Red cells exceed the limit as published (a value equal to a '<' limit fails); NS = not specified; a required parameter that was not measured is insufficient evidence. OLMS shown for comparison only.</p></div>`
    : `</div><p class="pp-foot">The laboratory's finding (grab sample). Limits shown: ${esc(lab ? lab.name : 'as printed')}. Red cells exceed the limit. OLMS = online monitoring system, shown for comparison.</p></div>`;
  return h;
}
function wireTabs(root) {
  root.querySelectorAll('.tab').forEach((t) => t.addEventListener('click', () => {
    const i = t.dataset.i;
    root.querySelectorAll('.tab').forEach((x) => x.setAttribute('aria-selected', String(x === t)));
    root.querySelectorAll('.panel').forEach((p) => { p.hidden = p.dataset.i !== i; });
  }));
}

/* ---------- map ---------- */
const COLORS = { green: '#18915a', red: '#d3352b', orange: '#e8820c' };
function pinIcon(status) {
  const c = COLORS[status];
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="36" height="46" viewBox="0 0 36 46" aria-hidden="true">
    <path d="M18 1.5C9.2 1.5 2.5 8.3 2.5 17c0 11.5 15.5 27.5 15.5 27.5S33.5 28.500 33.500 17C33.5 8.3 26.800 1.5 18 1.500z" fill="${c}" stroke="#fff" stroke-width="2"/>
    <circle cx="18" cy="17" r="9.5" fill="#fff"/>
    <path d="M11.200 18.200q3.400-3.200 6.800 0t6.800 0" stroke="${c}" stroke-width="2.200" fill="none" stroke-linecap="round"/>
    <path d="M18 8.500v3.200M14 11.700h8" stroke="${c}" stroke-width="1.800" stroke-linecap="round"/></svg>`;
  return L.divIcon({ className: 'stp-pin', html: svg, iconSize: [36, 46], iconAnchor: [18, 45], popupAnchor: [0, -40] });
}
const wtpIcon = L.divIcon({
  className: 'wtp-pin', iconSize: [18, 18], iconAnchor: [9, 9], popupAnchor: [0, -10],
  html: '<svg width="18" height="18" viewBox="0 0 18 18"><rect x="1" y="1" width="16" height="16" rx="4" fill="#6b8794" stroke="#fff" stroke-width="1.5"/><path d="M9 4.500c2 2.600 3 4 3 5.300a3 3 0 0 1-6 0C6 8.500 7 7.100 9 4.500z" fill="#fff"/></svg>',
});

const map = L.map('map', { zoomControl: true, preferCanvas: false }).setView([28.65, 77.15], 10);
const osm = L.tileLayer('/bridge/tile/osm/{z}/{x}/{y}', {
  maxZoom: 19, attribution: '© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors',
});
const sat = L.tileLayer('/bridge/tile/esri-imagery/{z}/{x}/{y}', {
  maxZoom: 19, attribution: 'Tiles © Esri — Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community',
});
const stpLayer = L.layerGroup();
const wtpLayer = L.layerGroup();
const baseMaps = { 'OpenStreetMap': osm, 'Satellite': sat };
osm.addTo(map);
stpLayer.addTo(map);

// Tell the user when tiles fail to load, instead of leaving a blank map.
const mapNote = document.createElement('div');
mapNote.className = 'map-note'; mapNote.hidden = true;
document.querySelector('.stage').appendChild(mapNote);
let tileErrors = 0;
[osm, sat].forEach((layer) => layer.on('tileerror', () => {
  if (!map.hasLayer(layer) || ++tileErrors < 4) return;
  mapNote.hidden = false;
  mapNote.textContent = 'Map tiles are not loading. Try the other basemap in the layer box (top right).';
}));
map.on('baselayerchange', () => { tileErrors = 0; mapNote.hidden = true; });
const overlays = { 'Water treatment plants': wtpLayer };
L.control.layers(baseMaps, overlays, { position: 'topright', collapsed: window.innerWidth < 760 }).addTo(map);

/* ---------- app state ---------- */
const state = { readings: null, locations: [], sites: new Map(), markers: new Map(), filter: new Set(['green', 'red', 'orange']), q: '' };

function openUnlocated(site) {
  $('#modalBody').innerHTML = siteHTML(site, state.readings) + `<p class="noloc-note">This plant has no location in the plant layer, so it is not shown on the map.</p>`;
  wireTabs($('#modalBody'));
  $('#modal').hidden = false;
  $('#modalX').focus();
}
const closeModal = () => { $('#modal').hidden = true; };
$('#modalX').addEventListener('click', closeModal);
$('#modal').addEventListener('click', (e) => { if (e.target.id === 'modal') closeModal(); });
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeModal(); });

function visible(site) {
  return state.filter.has(siteStatus(site)) && (!state.q || site.name.toLowerCase().includes(state.q));
}

function renderMap() {
  stpLayer.clearLayers(); wtpLayer.clearLayers(); state.markers.clear();
  state.locations.forEach((loc) => {
    if (loc.type === 'WTP') {
      L.marker([loc.lat, loc.lon], { icon: wtpIcon, title: loc.name + ' (WTP)' }).bindPopup(`<div class="pp"><div class="pp-head"><h3>${esc(loc.name)}</h3><p class="pp-meta">Water treatment plant · no effluent data</p></div></div>`).addTo(wtpLayer);
      return;
    }
    const site = state.sites.get(loc.siteId);
    if (!site) return;
    const m = L.marker([loc.lat, loc.lon], { icon: pinIcon(siteStatus(site)), title: site.name, riseOnHover: true });
    m.bindPopup(() => siteHTML(site, state.readings), { maxWidth: 440, minWidth: 280, autoPanPadding: [24, 24] });
    m.on('popupopen', (e) => wireTabs(e.popup.getElement()));
    state.markers.set(site.id, m);
    if (visible(site)) m.addTo(stpLayer);
  });
}

function renderSummary() {
  const sites = [...state.sites.values()];
  const counts = { green: 0, red: 0, orange: 0 };
  sites.forEach((s) => counts[siteStatus(s)]++);
  $('#statusBar').innerHTML = ['green', 'orange', 'red'].map((k) => `<span style="flex:${counts[k]};background:${COLORS[k]}" title="${statusText(k, true)}: ${counts[k]}"></span>`).join('');
  $('#chips').innerHTML = ['green', 'red', 'orange'].map((k) =>
    `<button type="button" class="chip s-${k}" data-k="${k}" aria-pressed="${state.filter.has(k)}"><b>${counts[k]}</b><small>${statusText(k)}</small></button>`).join('');
  $('#chips').querySelectorAll('.chip').forEach((c) => c.addEventListener('click', () => {
    const k = c.dataset.k;
    state.filter.has(k) ? state.filter.delete(k) : state.filter.add(k);
    refreshViews();
  }));
}

function renderList() {
  const hasLoc = new Set(state.locations.filter((l) => l.type === 'STP').map((l) => l.siteId));
  const sites = [...state.sites.values()].filter(visible)
    .sort((a, b) => RANK[siteStatus(b)] - RANK[siteStatus(a)] || a.name.localeCompare(b.name));
  const ul = $('#list');
  if (!sites.length) { ul.innerHTML = '<li class="empty">No plants match.</li>'; return; }
  ul.innerHTML = sites.map((s) => {
    const st = siteStatus(s);
    return `<li><button type="button" class="item" data-id="${esc(s.id)}"><i class="dot s-${st}"></i>
      <span class="nm"><b>${esc(s.name)}</b><span>${siteCapacity(s)} MGD · ${statusText(st)}</span></span>
      ${hasLoc.has(s.id) ? '' : '<span class="no-loc">no map point</span>'}</button></li>`;
  }).join('');
  ul.querySelectorAll('.item').forEach((b) => b.addEventListener('click', () => {
    const site = state.sites.get(b.dataset.id);
    const m = state.markers.get(site.id);
    if (m) {
      map.flyTo(m.getLatLng(), Math.max(map.getZoom(), 13), { duration: 0.6 });
      map.once('moveend', () => m.openPopup());
    } else openUnlocated(site);
    $('#side').classList.remove('open');
  }));
}

function refreshViews() { renderSummary(); renderMap(); renderList(); }

function applyData(readings, locations) {
  state.readings = readings; state.locations = locations;
  setProfile(CMP || readings.labStandard);
  state.sites = new Map(readings.sites.map((s) => [s.id, s]));
  $('#srcLine').textContent = readings.meta.issuedOn
    ? `${readings.meta.issuedBy || 'Laboratory'} · report issued ${fmtDate(readings.meta.issuedOn)}`
    : 'No report for this period';
  refreshViews();
}

let DATA = null;
function showPeriod(period, first) {
  applyData(DataService.readings(DATA, period), DataService.locations(DATA.plants));
  if (first) {
    const pts = state.locations.filter((l) => l.type === 'STP').map((l) => [l.lat, l.lon]);
    if (pts.length) map.fitBounds(pts, { padding: [50, 50] });
  }
}
async function load(first) {
  DATA = await DataService.load();
  const sel = $('#periodSel');
  if (!DATA.periods.length) {
    sel.innerHTML = '<option>No reports yet</option>';
    $('#list').innerHTML = '<li class="empty">No effluent reports loaded yet. An administrator runs the Effluent Reports driver.</li>';
    applyData({ meta: {}, standards: {}, sites: [] }, DataService.locations(DATA.plants));
    return;
  }
  fillProfiles();
  const keep = sel.value && DATA.periods.includes(sel.value) ? sel.value : DATA.periods[0];
  sel.innerHTML = DATA.periods.map((p) => `<option value="${esc(p)}">${esc(PERIOD_FMT(p))} (monthly report)</option>`).join('');
  sel.value = keep;
  showPeriod(keep, first);
}
$('#periodSel').addEventListener('change', (e) => showPeriod(e.target.value, false));
function fillProfiles() {
  const sel = $('#cmpSel');
  const order = { laboratory_header: 0, regulator_filing: 1, regulator_sheet: 2, judicial_order: 3, notification: 4, consent: 5, general_rule: 6, other: 7 };
  const stds = [...DATA.standards].sort((a, b) => (order[a.instrument_type] ?? 9) - (order[b.instrument_type] ?? 9) || a.name.localeCompare(b.name));
  sel.innerHTML = `<option value="">The laboratory's finding</option>` + stds.map((s) =>
    `<option value="${esc(s.id)}">${esc(s.name)}${s.status === 'under_appeal' ? ' — under appeal' : ''}</option>`).join('');
  sel.disabled = !stds.length;
}
$('#cmpSel').addEventListener('change', (e) => {
  CMP = DATA.standards.find((s) => s.id === e.target.value) || null;
  setProfile(CMP || state.readings.labStandard);
  $('#cmpNote').textContent = CMP ? [CMP.authority, CMP.jurisdiction, CMP.status && CMP.status.replace('_', ' ')].filter(Boolean).join(' · ') : '';
  refreshViews();
});

$('#q').addEventListener('input', (e) => { state.q = e.target.value.trim().toLowerCase(); renderMap(); renderList(); });
$('#sheetToggle').addEventListener('click', () => {
  const o = $('#side').classList.toggle('open');
  $('#sheetToggle').setAttribute('aria-expanded', String(o));
  setTimeout(() => map.invalidateSize(), 50);
});

AOS.boot(() => load(true)).catch((err) => { $('#list').innerHTML = `<li class="empty">Could not load data: ${esc(err.message)}</li>`; });
