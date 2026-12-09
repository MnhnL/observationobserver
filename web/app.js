// observationobserver viewer: reads data/cell_month.parquet + data/taxa.parquet with DuckDB-WASM, applies the
// yearly presence rule in SQL, and draws H3 cells with deck.gl on a MapLibre globe.
import * as duckdb from './vendor/esm/duckdb-wasm.js';

const DATA = '../data/';
// Cells are drawn as flat polygons lifted this far above the globe surface: avoids
// z-fighting with the basemap while the depth test still hides cells on the far side.
const LIFT_M = 5000;
const FLASH_LIFT_M = 9000; // flash layer sits just above the cells
const BORDER_DIM = 0.5;    // opacity of basemap country borders

// Offline basemap: Natural Earth 1:50m land, lakes and country borders (vendor/basemap/).
const VENDOR = new URL('vendor/', location.href).href;
const OCEAN = '#cdd5d9';
const BASEMAP = {
  version: 8,
  sources: {
    land: { type: 'geojson', data: `${VENDOR}basemap/land.geojson`, attribution: 'Natural Earth' },
    lakes: { type: 'geojson', data: `${VENDOR}basemap/lakes.geojson` },
    borders: { type: 'geojson', data: `${VENDOR}basemap/borders.geojson` },
  },
  layers: [
    { id: 'ocean', type: 'background', paint: { 'background-color': OCEAN } },
    { id: 'land', type: 'fill', source: 'land', paint: { 'fill-color': '#f4f4f1' } },
    { id: 'lakes', type: 'fill', source: 'lakes', paint: { 'fill-color': OCEAN } },
    { id: 'borders', type: 'line', source: 'borders', paint: { 'line-color': '#7d848a', 'line-width': 0.6, 'line-opacity': BORDER_DIM } },
  ],
};
const { MapboxOverlay, PolygonLayer, SolidPolygonLayer, ScatterplotLayer, TextLayer, LineLayer, PathLayer } = deck;

// ---------- overlays: named point layers from web/layers/*.csv ----------
// Sources: Wikipedia "List of busiest container ports" (2025 TEU) and "List of busiest airports
// by passenger traffic" (2025); coordinates from Natural Earth / Wikidata (ports) and OurAirports.
const OVERLAYS = {
  ports: { file: 'layers/ports.csv', color: [31, 111, 139], label: (d) => d.name,
           info: (d) => `#${d.rank} ${d.name}, ${d.country}\n${(+d.teu).toLocaleString()} TEU (2025)` },
  airports: { file: 'layers/airports.csv', color: [106, 61, 154], label: (d) => d.iata,
              info: (d) => `#${d.rank} ${d.name} (${d.iata}), ${d.country}\n${(+d.passengers).toLocaleString()} passengers (2025)` },
};
const OVERLAY_LIFT_M = 15000; // above cells and flashes
const NEVER = Infinity;       // "not reached"
const overlayData = {};       // name → rows of web/layers/<name>.csv; a Promise while loading

// CSV without quoted fields (the files are written that way): header row → objects.
async function loadCsv(url) {
  const [head, ...lines] = (await (await fetch(url, { cache: 'no-cache' })).text()).trim().split(/\r?\n/);
  const cols = head.split(',');
  return lines.map((l) => Object.fromEntries(l.split(',').map((v, i) => [cols[i], v])));
}

// When the loaded species first reached a point of interest: earliest first presence in the
// point's H3 cell or its 6 neighbours (ports and airports often sit just off the cells with
// records). Cached per point until the species/criteria change (state.cells is replaced then).
function reachedAt(d) {
  if (d.reachedFor !== state.cells) {
    d.reachedFor = state.cells;
    d.reached = NEVER;
    if (state.cells.length) {
      const res = h3.getResolution(state.cells[0].hex);
      for (const hex of h3.gridDisk(h3.latLngToCell(+d.lat, +d.lon, res), 1)) {
        d.reached = Math.min(d.reached, state.firstSeen.get(hex) ?? NEVER);
      }
    }
  }
  return d.reached;
}

// Dots + labels for every ticked overlay, derived from the checkboxes at each draw (so restored
// form state after a reload is honoured too). A ticked overlay without data starts loading and
// is drawn when it arrives. "Only once reached" filters the rows in JS for dots and labels alike;
// the filtered array is reused until the set changes (points get reached in time order, so the
// number reached identifies the set), so deck.gl doesn't re-layout the labels every frame.
const overlayView = {}; // name → { cells, rows }: last filtered rows, reused while unchanged
function shownOverlays() {
  const onlyReached = $('poiReached').checked;
  return [...document.querySelectorAll('.overlay:checked')].flatMap(({ value: name }) => {
    const data = overlayData[name];
    if (!data) {
      overlayData[name] = loadCsv(OVERLAYS[name].file)
        .then((rows) => { overlayData[name] = rows; })
        .catch((e) => { delete overlayData[name]; status(`${name}: ${e.message}`); })
        .finally(drawLayers);
      return [];
    }
    if (data instanceof Promise) return [];
    let rows = data;
    if (onlyReached) {
      const reached = data.filter((d) => reachedAt(d) <= state.t);
      const v = overlayView[name];
      if (!v || v.cells !== state.cells || v.rows.length !== reached.length) {
        overlayView[name] = { cells: state.cells, rows: reached };
      }
      rows = overlayView[name].rows;
    }
    const o = OVERLAYS[name];
    const pos = (d) => [+d.lon, +d.lat, OVERLAY_LIFT_M];
    return [
      new ScatterplotLayer({
        id: `${name}-dots`, data: rows, getPosition: pos, getFillColor: o.color, getLineColor: [255, 255, 255],
        stroked: true, lineWidthUnits: 'pixels', getLineWidth: 1, radiusUnits: 'pixels', getRadius: 4, pickable: true,
      }),
      new TextLayer({
        id: `${name}-labels`, data: rows, getPosition: pos, getText: o.label, characterSet: 'auto',
        getSize: 11, getColor: o.color, getPixelOffset: [0, -11], fontWeight: 600,
        fontSettings: { sdf: true }, outlineWidth: 3, outlineColor: [255, 255, 255, 230],
      }),
    ];
  });
}

// H3 cell → [[lng, lat, z], ...], cached across taxa. Longitudes are unwrapped so cells
// crossing the antimeridian don't span the whole globe.
const outlines = new Map();
function outline(hex) {
  let ring = outlines.get(hex);
  if (!ring) {
    const b = h3.cellToBoundary(hex, true);
    const wrap = Math.max(...b.map((p) => p[0])) - Math.min(...b.map((p) => p[0])) > 180;
    ring = b.map(([lng, lat]) => [wrap && lng < 0 ? lng + 360 : lng, lat, LIFT_M]);
    outlines.set(hex, ring);
  }
  return ring;
}
const flashOutlines = new Map();
function flashOutline(hex) {
  let ring = flashOutlines.get(hex);
  if (!ring) flashOutlines.set(hex, (ring = outline(hex).map(([x, y]) => [x, y, FLASH_LIFT_M])));
  return ring;
}

// ---------- early warning (pipeline/b0*.py): region outline and warned species ----------
const ews = { paths: [], report: null };
const EWS_LIFT_M = 16000; // above everything else

async function loadEws() {
  const get = (f) => fetch(`${DATA}ews/${f}`, { cache: 'no-cache' }).then((r) => (r.ok ? r.json() : null)).catch(() => null);
  const [region, report] = await Promise.all([get('region.geojson'), get('warnings.json')]);
  // outer rings of the region's polygons
  for (const f of region?.features ?? []) {
    const polys = f.geometry.type === 'MultiPolygon' ? f.geometry.coordinates : [f.geometry.coordinates];
    ews.paths.push(...polys.map((p) => p[0].map(([x, y]) => [x, y, EWS_LIFT_M])));
  }
  ews.report = report;
  if (!report) return;
  const esc = (x) => String(x ?? '').replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);
  const m = report.model_metrics;
  $('ewsInfo').textContent = `Top ${report.warnings.length} of ${report.species_scored.toLocaleString()} species near ${report.region} · snapshot ${report.snapshot}`;
  $('ewsInfo').title = `Species with records near the region but none in it, ranked by how their recent records `
    + `resemble the approach of known invasive species. Tested on held-out invasive species, a top ${m.top_n} list `
    + `warned ${Math.round(m.arrivals_warned * 100)}% of their arrivals, a median of ${m.median_lead_years} years ahead; `
    + `most listed species are natives not yet recorded in the region.`;
  const item = (w) => {
    const shown = state.taxa.has(w.specieskey);
    return `<li data-key="${esc(w.specieskey)}" class="${shown ? 'shown' : ''}"
      title="${shown ? 'Show on the map' : 'Not in the viewer data yet: rerun pipeline a01-a03'}">
      <b>${esc(w.name)}</b>${w.new ? ' <span class="new">new</span>' : ''}<br>
      <small>${esc(w.class ?? w.kingdom)} · ${w.nearest_km} km away (${w.last_year_nearest}) · nearby since ${w.first_year_nearby}
      ${w.approach_km_per_year >= 1 ? ` · approaching ${w.approach_km_per_year} km/yr` : ''}</small></li>`;
  };
  $('ewsList').innerHTML = report.warnings.map(item).join('');
  $('ewsList').onclick = (e) => {
    const key = e.target.closest('li')?.dataset.key;
    if (!state.taxa.has(key)) return;
    $('taxon').value = key;
    loadTaxon({ reset: true });
  };
  $('ews').hidden = false;
}

function regionLayer() {
  return ews.paths.length && new PathLayer({
    id: 'region', data: ews.paths, getPath: (p) => p,
    getColor: [200, 30, 30], widthUnits: 'pixels', getWidth: 2,
  });
}

const $ = (id) => document.getElementById(id);
const status = (msg) => { Object.assign($('status'), { textContent: msg, title: msg }); };

// Sequential palettes (5 stops, low → high). Selected in Advanced → Palette.
const PALETTES = {
  viridis: [[68, 1, 84], [59, 82, 139], [33, 145, 140], [94, 201, 98], [253, 231, 37]],
  inferno: [[0, 0, 4], [87, 16, 110], [188, 55, 84], [249, 142, 9], [252, 255, 164]],
  cividis: [[0, 34, 78], [61, 77, 110], [124, 123, 120], [187, 175, 113], [254, 232, 56]],
};
const palette = () => PALETTES[document.getElementById('palette')?.value] ?? PALETTES.viridis;
function ramp(t) {
  const p = palette();
  const x = Math.min(Math.max(t, 0), 1) * (p.length - 1);
  const i = Math.min(Math.floor(x), p.length - 2);
  const f = x - i;
  return p[i].map((c, k) => Math.round(c + (p[i + 1][k] - c) * f));
}

// ---------- DuckDB ----------
async function initDb() {
  // Local DuckDB-WASM build (exception-handling variant).
  const worker = new Worker(`${VENDOR}duckdb/duckdb-browser-eh.worker.js`);
  const db = new duckdb.AsyncDuckDB(new duckdb.ConsoleLogger(duckdb.LogLevel.WARNING), worker);
  await db.instantiate(`${VENDOR}duckdb/duckdb-eh.wasm`);
  // Load extensions (parquet) from vendor/ instead of extensions.duckdb.org.
  const setup = await db.connect();
  await setup.query(`SET custom_extension_repository = '${VENDOR}duckdb/extensions'`);
  await setup.query(`SET autoinstall_extension_repository = '${VENDOR}duckdb/extensions'`);
  await setup.close();
  // Whole-file fetch: simple static servers (python http.server) don't do range requests.
  // 'no-cache' = always revalidate (unchanged files aren't downloaded again), so new pipeline output
  // is picked up even though simple servers send no cache headers.
  for (const f of ['cell_month.parquet', 'taxa.parquet']) {
    const res = await fetch(DATA + f, { cache: 'no-cache' });
    if (!res.ok) throw new Error(`${f}: HTTP ${res.status}`);
    await db.registerFileBuffer(f, new Uint8Array(await res.arrayBuffer()));
  }
  return db.connect();
}

const rows = (table) => table.toArray().map((r) => r.toJSON());

// Presence rule: a cell counts in a year if the summed monthly facts meet all thresholds.
// n_days is additive across months (days in different months are distinct); recorders/datasets are not.
const PRESENCE_SQL = `
  SELECT format('{:x}', h3) AS hex, year::INTEGER AS year, sum(n_records)::INTEGER AS n,
         -- first / last known month with records (month 0 = unknown; NULL if only unknown months)
         min(month) FILTER (WHERE month > 0)::INTEGER AS m0,
         max(month) FILTER (WHERE month > 0)::INTEGER AS m1,
         -- records per month (month 0 = unknown), for the histogram
         list(month::INTEGER ORDER BY month) AS ms, list(n_records ORDER BY month) AS ns
  FROM 'cell_month.parquet'
  WHERE specieskey = ?
  GROUP BY h3, year
  -- a month with records has at least one day, even if none was given
  HAVING sum(n_records) >= ? AND sum(greatest(n_days, 1)) >= ? AND count(*) >= ?`;

// ---------- app ----------
// Time is continuous (fractional year t). Presence is decided per year by the criteria; within
// a year a cell appears at the first month with records (event time = year + (m0 - 1) / 12).
// Slider, histogram and arrow keys work in months: month index = year * 12 + (month - 1).
const state = {
  t: 0,                 // current time, fractional year
  month: 0,             // month index of t, drives slider and histogram
  minYear: 0, maxYear: 0,
  taxa: new Map(),      // specieskey → taxa.parquet row (names, group)
  raf: null,            // playback animation frame
  presence: [],         // [{hex, year, n, m0}] cell-years meeting the criteria
  cells: [],            // [{hex, first, years: Int16Array, times: Float32Array, counts: Int32Array}], sorted by year
  firstSeen: new Map(), // hex → time of first presence (for points of interest)
  probe: null,          // last Shift+click search {lng, lat, until}, drawn as a fading circle
  maxCount: 1,          // max records in any cell-year of the species (colour scale)
  alpha: new Float32Array(0), rgb: [],   // per cell, for the current t
  fresh: [], flashI: [],                 // cells flashing now, and their intensity
};
let conn, presenceStmt, overlay, setProjection;

// Data sources: GBIF snapshot and processing date from cell_month.parquet's metadata (a03).
async function loadProvenance() {
  try {
    const meta = Object.fromEntries(rows(await conn.query(
      `SELECT decode(key) AS k, decode(value) AS v FROM parquet_kv_metadata('cell_month.parquet')`)).map((r) => [r.k, r.v]));
    const snapshot = meta.gbif_snapshot ?? 'unknown';
    $('srcSnapshot').textContent = snapshot;
    $('srcCreated').textContent = meta.created?.slice(0, 10) ?? 'unknown';
    $('secSources').querySelector('.sum').textContent = `GBIF ${snapshot}`;
  } catch (e) {
    console.warn('provenance', e);
  }
}

// Right panel: what each closed section's heading says, and options shown only while the
// setting they refine is on.
function syncSettings() {
  const sum = (id, text) => { $(id).querySelector('.sum').textContent = text; };
  const selText = (id) => $(id).selectedOptions[0]?.textContent ?? '';
  sum('secCells', $('showCells').checked ? `by ${selText('colorBy')}, ${selText('palette').split(' ')[0]}` : 'hidden');
  const fronts = $('fronts').checked;
  $('frontOpts').hidden = !fronts;
  sum('secFronts', fronts ? `on, lost after ${$('lossYears').value} yrs${$('frontFill').checked ? ', filled' : ''}` : 'off');
  const pois = [...document.querySelectorAll('.overlay:checked')].map((c) => c.value);
  $('poiOpts').hidden = !pois.length;
  sum('secPoi', pois.length ? pois.join(', ') + ($('poiReached').checked ? ', once reached' : '') : 'none');
  sum('secMap', `${document.querySelector('input[name=proj]:checked').nextElementSibling.textContent}, backdrop ${$('backdrop').value}%`);
  const [r, d, m] = ['minRecords', 'minDays', 'minMonths'].map((id) => +$(id).value);
  const rule = [r > 1 && `≥${r} records`, d > 1 && `≥${d} days`, m > 1 && `≥${m} months`].filter(Boolean);
  sum('secData', (rule.length ? rule.join(', ') : 'any record') + ($('spreadDates').checked ? '' : ', no spreading'));
}

// playback speed, years per second: the slider is log2 of it (0.25 .. 8)
const speed = () => 2 ** +$('speed').value;
function syncSpeed() {
  const s = speed();
  $('speedLabel').textContent = `${+s.toFixed(s < 1 ? 2 : 1)} yr/s`;
}
const MIN_ALPHA = 0.04; // cells fainter than this are hidden
const FADE_IN = 0.25;   // years for a (re)appearing cell to fade in
const FLASH_Y = 0.5;    // years a newly appearing cell flashes

// ---------- fade ----------
// Fade slider 0..100 → half-life in years: 0 = ∞ (cumulative), 100 = 0 (current year only:
// visible for one year after the last presence), in between log-spaced from 40 y to 0.25 y.
function halfLife() {
  const s = +$('fade').value;
  if (s <= 0) return Infinity;
  if (s >= 100) return 0;
  return 40 * (0.25 / 40) ** ((s - 1) / 98);
}
function fadeLabel(h) {
  return h === Infinity ? '∞ (cumulative)' : h === 0 ? 'current year only' : `half-life ${h < 2 ? h.toFixed(1) : Math.round(h)} y`;
}

// Index of the last value ≤ x in a sorted array (binary search), or -1.
function lastIdx(arr, x) {
  let lo = 0, hi = arr.length - 1, r = -1;
  while (lo <= hi) {
    const m = (lo + hi) >> 1;
    if (arr[m] <= x) { r = m; lo = m + 1; } else hi = m - 1;
  }
  return r;
}

// Opacity after `age` years without presence.
function decay(age, h) {
  const a = h === Infinity ? 1 : h === 0 ? (age < 1 ? 1 : 0) : 0.5 ** (age / h);
  return a < MIN_ALPHA ? 0 : a;
}
// Decay since the last presence event, faded in over FADE_IN from the opacity the cell had when
// it was observed again (0 if it was invisible).
function alphaAt(c, t, h) {
  const i = lastIdx(c.times, t);
  if (i < 0) return 0;
  const before = i > 0 ? decay(c.times[i] - c.times[i - 1], h) : 0;
  return decay(t - c.times[i], h) * (before + (1 - before) * Math.min(1, (t - c.times[i]) / FADE_IN));
}
// Flash intensity (0..1) of a cell that (re)appeared from invisible within the last FLASH_Y years.
function flashAt(c, t, h) {
  const i = lastIdx(c.times, t);
  if (i < 0 || (i > 0 && decay(c.times[i] - c.times[i - 1], h) > 0)) return 0;
  return Math.max(0, 1 - (t - c.times[i]) / FLASH_Y);
}

// ---------- colour ----------
// age: years since last presence (0 = bright, AGE_MAX+ = dark); first: year of first presence;
// count: records in the cell's last presence year (log scale); fixed: one colour.
const AGE_MAX = 20;
const FIXED = [232, 89, 12];
function cellColor(c, t, by) {
  const i = lastIdx(c.times, t);
  if (by === 'age') return ramp(1 - (t - c.times[i]) / AGE_MAX);
  if (by === 'first') return ramp((c.first - state.minYear) / Math.max(state.maxYear - state.minYear, 1));
  if (by === 'count') return ramp(Math.log1p(c.counts[i]) / Math.log1p(state.maxCount));
  return FIXED;
}
function legendHtml(by) {
  const bar = `<div class="bar" style="background:linear-gradient(90deg,${palette().map((c) => `rgb(${c})`).join(',')})"></div>`;
  if (by === 'age') return `<span>${AGE_MAX}+ y ago</span>${bar}<span>now</span>`;
  if (by === 'first') return `<span>${state.minYear}</span>${bar}<span>${state.maxYear}</span>`;
  if (by === 'count') return `<span>1 record</span>${bar}<span>${state.maxCount.toLocaleString()}</span>`;
  return `<span style="display:inline-block;width:12px;height:10px;border-radius:2px;background:rgb(${FIXED})"></span><span>present</span>`;
}

// Fixed-width time label, MM/YYYY.
const monthOf = (t) => Math.floor(t * 12 + 1e-6);
const minMonth = () => state.minYear * 12;
const maxMonth = () => state.maxYear * 12 + 11;
const monthLabel = (m) => `${String((m % 12) + 1).padStart(2, '0')}/${Math.floor(m / 12)}`;
const timeLabel = (t) => `${String(Math.min(12, Math.floor((t % 1) * 12) + 1)).padStart(2, '0')}/${Math.floor(t)}`;

// ---------- Shift+click: jump to the first record near a place ----------
// Finds the earliest first presence among cells whose centre is within PROBE_KM of the clicked
// point and sets the timeline to the end of the year before, so playing shows the arrival.
const PROBE_KM = 250;
const PROBE_SHOW_MS = 2000; // how long the searched circle stays visible
const cellCenters = new Map(); // hex → [lat, lng]
function km(lat1, lng1, lat2, lng2) {
  const r = Math.PI / 180;
  const a = Math.sin(((lat2 - lat1) * r) / 2) ** 2 +
    Math.cos(lat1 * r) * Math.cos(lat2 * r) * Math.sin(((lng2 - lng1) * r) / 2) ** 2;
  return 2 * 6371 * Math.asin(Math.sqrt(a));
}
function probe(lng, lat) {
  let best = null;
  for (const c of state.cells) {
    if (!cellCenters.has(c.hex)) cellCenters.set(c.hex, h3.cellToLatLng(c.hex));
    const [clat, clng] = cellCenters.get(c.hex);
    const d = km(lat, lng, clat, clng);
    if (d <= PROBE_KM && (!best || c.times[0] < best.t)) best = { t: c.times[0], d };
  }
  state.probe = { lng, lat, until: performance.now() + PROBE_SHOW_MS };
  if (!best) {
    status(`No records within ${PROBE_KM} km of the clicked point`);
    drawLayers();
  } else {
    status(`First record within ${PROBE_KM} km: ${timeLabel(best.t)} (${Math.round(best.d)} km away)`);
    setTime(Math.max(monthOf(best.t) - 12, minMonth())); // a year before the first record
  }
  // keep redrawing while the circle is shown (playback already redraws every frame)
  const fade = () => { drawLayers(); if (performance.now() < state.probe.until) requestAnimationFrame(fade); };
  if (!state.raf) requestAnimationFrame(fade);
}
// ---------- fronts: zero line of a signed time distance (level-set method) ----------
// Each cell has occupancy intervals [start, end) (end = Infinity: still present at the data's end),
// from the presence years under the current thresholds: gaps of up to `lossYears` years without
// records are bridged, longer ones split the history (lost, possibly recolonised); a last presence
// within `lossYears` of the data's end stays open (reporting lag).
// At time t each cell gets phi = +(time to its nearest own change of state) if occupied, else
// -(time to it); cells never occupied (the ring around the data) get -Infinity. Neighbouring cell
// centres form a triangle mesh; the front is the line phi = 0, linear inside each triangle. With
// arrivals only, phi = t - T, i.e. exactly the level line T = t.
const FRONT_COLOR = [190, 20, 60];        // advancing: the unoccupied neighbour gets occupied next
const RETREAT_COLOR = [30, 90, 200, 210]; // retreating: the unoccupied neighbour was lost
const EDGE_COLOR = [110, 110, 110, 200];  // data or range edge: the neighbour is never occupied
const front = { mesh: null };
const NONE = new Float64Array(0);

// Occupancy intervals of one cell, flat [s0, e0, s1, e1, ...].
function intervals(c, lossYears) {
  const out = [];
  let start = c.times[0], lastYear = c.years[0], lastEnd = c.ends[0];
  for (let i = 1; i < c.years.length; i++) {
    if (c.years[i] - lastYear - 1 > lossYears) { // too long without records: lost
      out.push(start, lastEnd);
      start = c.times[i];
    }
    lastYear = c.years[i];
    lastEnd = c.ends[i];
  }
  out.push(start, state.maxYear - lastYear <= lossYears ? Infinity : lastEnd);
  return Float64Array.from(out);
}

// Values per cell: occupancy intervals from the presence years; the neighbours without records are
// never occupied (no intervals), so every zero line around the data closes.
function frontValues() {
  const lossYears = Math.max(1, +$('lossYears').value || 5);
  const values = new Map(state.cells.map((c) => [c.hex, intervals(c, lossYears)]));
  for (const c of state.cells) {
    for (const h of h3.gridDisk(c.hex, 1)) if (!values.has(h)) values.set(h, NONE);
  }
  return values;
}

// Triangles of neighbouring cells that all have a value; each emitted once (from its smallest cell).
function buildMesh(values) {
  const hexes = [...values.keys()];
  const index = new Map(hexes.map((h, i) => [h, i]));
  const pos = hexes.map((h) => { const [lat, lng] = h3.cellToLatLng(h); return [lng, lat]; });
  const iv = hexes.map((h) => values.get(h));
  const tris = [];
  for (const h of hexes) {
    let ring;
    try { ring = h3.gridRingUnsafe(h, 1); } catch { continue; } // pentagons: skipped
    for (let i = 0; i < ring.length; i++) {
      const a = ring[i], b = ring[(i + 1) % ring.length];
      if (index.has(a) && index.has(b) && h < a && h < b) tris.push(index.get(h), index.get(a), index.get(b));
    }
  }
  const n = hexes.length;
  // static triangle polygons for the interior fill (longitudes unwrapped within each triangle)
  const unwrap = (x, ref) => (x - ref > 180 ? x - 360 : ref - x > 180 ? x + 360 : x);
  const triPolys = [];
  for (let k = 0; k < tris.length; k += 3) {
    const [a, b, c] = [pos[tris[k]], pos[tris[k + 1]], pos[tris[k + 2]]];
    triPolys.push([a, b, c].map(([x, y]) => [unwrap(x, a[0]), y, FILL_LIFT_M]));
  }
  return {
    pos, iv, tris: Int32Array.from(tris), triPolys,
    phi: new Float64Array(n), next: new Int8Array(n), inside: new Uint8Array(tris.length / 3),
  };
}

// phi and, for unoccupied cells, which change comes next: 1 = arrival (advance), 2 = it was lost
// (retreat), 0 = never occupied.
function signedTimes(m, t) {
  for (let v = 0; v < m.iv.length; v++) {
    const iv = m.iv[v];
    if (!iv.length) { m.phi[v] = -Infinity; m.next[v] = 0; continue; }
    // last interval starting before t (strictly: at exactly its start a cell is still unoccupied,
    // "arriving now", consistent with the sign test phi > 0 below)
    let k = -1;
    for (let lo = 0, hi = iv.length / 2 - 1; lo <= hi;) {
      const mid = (lo + hi) >> 1;
      if (iv[2 * mid] < t) { k = mid; lo = mid + 1; } else hi = mid - 1;
    }
    if (k >= 0 && t < iv[2 * k + 1]) { // occupied
      m.phi[v] = Math.min(t - iv[2 * k], iv[2 * k + 1] - t);
      continue;
    }
    const sinceLoss = k >= 0 ? t - iv[2 * k + 1] : Infinity;
    const untilArrival = 2 * (k + 1) < iv.length ? iv[2 * (k + 1)] - t : Infinity;
    m.phi[v] = -Math.min(sinceLoss, untilArrival);
    m.next[v] = untilArrival <= sinceLoss ? 1 : 2;
  }
}

// Rebuild the mesh for the current species (after a species switch, a threshold or loss-years
// change, or switching fronts on).
function syncFront() {
  front.mesh = $('fronts').checked ? buildMesh(frontValues()) : null;
  drawLayers();
}

// Marching triangles on phi = 0. A crossing between two cells with finite phi is interpolated; its
// kind comes from the unoccupied cell: about to be occupied = 'front', lost = 'retreat'. A crossing
// towards a never-occupied cell (-Infinity) has no position information, so it sits halfway, on the
// shared hexagon edge ('edge'). Mixed segments are split in the middle.
const KIND = ['edge', 'front', 'retreat'];
// Returns the line segments and (with fill) the clipped interior polygons of the triangles the line
// passes through; m.inside marks the triangles entirely inside the occupied area (filled as a whole).
function frontSegments(m, t, fill = false) {
  signedTimes(m, t);
  const segs = [], clip = [];
  const { phi, next, pos, tris, inside } = m;
  // crossing on the edge between vertices i and j (one occupied, one not)
  const cross = (i, j) => {
    const out = phi[i] > 0 ? j : i; // the unoccupied end decides the kind
    const edge = phi[i] === -Infinity || phi[j] === -Infinity;
    const f = edge ? 0.5 : phi[i] / (phi[i] - phi[j]);
    const [x1, y1] = pos[i];
    let [x2, y2] = pos[j];
    if (x2 - x1 > 180) x2 -= 360; else if (x1 - x2 > 180) x2 += 360; // across the antimeridian
    return { p: [x1 + f * (x2 - x1), y1 + f * (y2 - y1), OVERLAY_LIFT_M], kind: KIND[next[out]] };
  };
  const vertex = (i, ref) => { const [x, y] = pos[i]; return [x - ref > 180 ? x - 360 : ref - x > 180 ? x + 360 : x, y, OVERLAY_LIFT_M]; };
  for (let k = 0; k < tris.length; k += 3) {
    const a = tris[k], b = tris[k + 1], c = tris[k + 2];
    const sa = phi[a] > 0, sb = phi[b] > 0, sc = phi[c] > 0;
    inside[k / 3] = sa && sb && sc;
    if (sa === sb && sb === sc) continue;
    if (fill) { // occupied part of the triangle: walk its edges, keeping inside vertices and crossings
      const poly = [];
      for (const [i, si, j, sj] of [[a, sa, b, sb], [b, sb, c, sc], [c, sc, a, sa]]) {
        if (si) poly.push(vertex(i, pos[a][0]));
        if (si !== sj) poly.push(cross(i, j).p);
      }
      clip.push(poly);
    }
    // the two edges whose ends lie on different sides of zero
    const p = sa !== sb ? cross(a, b) : cross(b, c);
    const q = sa !== sc ? cross(a, c) : cross(b, c);
    if (p.kind === q.kind) segs.push({ from: p.p, to: q.p, kind: p.kind });
    else {
      const mid = [(p.p[0] + q.p[0]) / 2, (p.p[1] + q.p[1]) / 2, OVERLAY_LIFT_M];
      segs.push({ from: p.p, to: mid, kind: p.kind }, { from: mid, to: q.p, kind: q.kind });
    }
  }
  return { segs, clip };
}

// Interior of the occupied area, translucent: whole triangles (static geometry, only their colour
// changes per frame) plus the clipped triangles along the line.
const FILL_COLOR = [190, 20, 60, 40];
// The fill writes no depth: the whole-triangle layer also draws the (invisible) triangles under
// the clipped ones, at the same height, which would otherwise fight over depth (z-fighting). It
// sits a little below the front lines and points of interest, so those always stay in front.
const FILL_LIFT_M = 12000;
function frontFillLayers(geo) {
  const m = front.mesh;
  const noDepthWrite = { depthWriteEnabled: false };
  return [
    new SolidPolygonLayer({
      id: 'front-fill', data: m.triPolys, getPolygon: (d) => d,
      getFillColor: (d, { index }) => (m.inside[index] ? FILL_COLOR : [0, 0, 0, 0]),
      updateTriggers: { getFillColor: [state.t, front.mesh] },
      parameters: noDepthWrite,
    }),
    new SolidPolygonLayer({
      id: 'front-fill-edge', data: geo.clip, getPolygon: (d) => d.map(([x, y]) => [x, y, FILL_LIFT_M]),
      getFillColor: FILL_COLOR, parameters: noDepthWrite,
    }),
  ];
}

function frontLayer() {
  if (!front.mesh) return null;
  const fill = $('frontFill').checked;
  const geo = frontSegments(front.mesh, state.t, fill);
  const color = (d) => (d.kind === 'edge' ? EDGE_COLOR : d.kind === 'retreat' ? RETREAT_COLOR : FRONT_COLOR);
  return [...(fill ? frontFillLayers(geo) : []), new LineLayer({
    id: 'front', data: geo.segs,
    getSourcePosition: (d) => d.from, getTargetPosition: (d) => d.to,
    getColor: color,
    getWidth: (d) => (d.kind === 'edge' ? 1 : d.kind === 'retreat' ? 2 : 3), widthUnits: 'pixels',
  })];
}

function probeLayer() {
  const p = state.probe;
  if (!p || performance.now() >= p.until) return null;
  return new ScatterplotLayer({
    id: 'probe', data: [p], getPosition: (d) => [d.lng, d.lat, OVERLAY_LIFT_M],
    getRadius: PROBE_KM * 1000, radiusUnits: 'meters', filled: false, stroked: true,
    getLineColor: [255, 80, 0, Math.round(255 * (p.until - performance.now()) / PROBE_SHOW_MS)],
    lineWidthUnits: 'pixels', getLineWidth: 2,
    updateTriggers: { getLineColor: [performance.now()] },
  });
}

// When a cell appears within a year. Known first month: its start, or with "spread dates" a fixed
// pseudo-random point within that month (so a month's cells don't all pop up at once). Only
// unknown months (year-only records, 1-January placeholders): the year's start, or with "spread
// dates" a fixed pseudo-random point within the year. Pseudo-random = a hash of cell and year, so
// the picture is the same every time.
function hashFrac(hex, year) {
  let h = 2166136261; // FNV-1a
  for (const ch of hex + year) h = Math.imul(h ^ ch.charCodeAt(0), 16777619);
  return (h >>> 0) / 4294967296;
}
function appearTime(hex, d) {
  const spread = $('spreadDates').checked;
  if (d.m0) return d.year + (d.m0 - 1 + (spread ? hashFrac(hex, d.year) : 0)) / 12;
  return d.year + (spread ? hashFrac(hex, d.year) : 0);
}

// Species switch: stop playback and reset to the start. After any (re)load, a slider sitting at
// the very start jumps to the species' first year with data.
async function loadTaxon({ reset = false } = {}) {
  if (reset) {
    stopPlay();
    state.month = minMonth();
  }
  showWiki(state.taxa.get($('taxon').value));
  const args = [$('taxon').value, +$('minRecords').value, +$('minDays').value, +$('minMonths').value];
  status('Querying…');
  const t0 = performance.now();
  state.presence = rows(await presenceStmt.query(...args));
  const byCell = new Map();
  for (const d of state.presence) {
    if (!byCell.has(d.hex)) byCell.set(d.hex, []);
    byCell.get(d.hex).push(d);
  }
  state.cells = [...byCell].map(([hex, ds]) => {
    ds.sort((a, b) => a.year - b.year);
    return {
      hex, first: ds[0].year,
      years: Int16Array.from(ds, (d) => d.year),
      times: Float32Array.from(ds, (d) => appearTime(hex, d)),
      ends: Float32Array.from(ds, (d) => (d.m1 ? d.year + d.m1 / 12 : d.year + 1)), // end of the last month with records
      counts: Int32Array.from(ds, (d) => d.n),
    };
  });
  state.maxCount = state.presence.reduce((m, d) => Math.max(m, d.n), 1);
  state.firstSeen = new Map(state.cells.map((c) => [c.hex, c.times[0]]));
  syncFront();
  computeHist();
  status(`${state.presence.length.toLocaleString()} cell-years, ${state.cells.length.toLocaleString()} cells · ${Math.round(performance.now() - t0)} ms`);
  if (state.month === minMonth()) setTime(firstMonth()); else render();
}

// ---------- species picture and Wikipedia link ----------
// Looked up live from Wikidata (item by Catalogue of Life ID P10585, else by scientific name
// P225; its image P18 and English Wikipedia article) and Wikimedia Commons (thumbnail + credit).
// Without a picture (or offline) the frame says so; the link then searches Wikipedia for the name.
// Successful lookups are cached for the session.
const wikiInfo = new Map(); // specieskey → Promise<{photo: {thumb, source, credit, license} | null, wiki} | null>

async function wikiApi(base, params) {
  const url = new URL(base);
  for (const [k, v] of Object.entries({ ...params, format: 'json', origin: '*' })) url.searchParams.set(k, v);
  const res = await fetch(url);
  if (!res.ok) throw new Error(`${url.host}: HTTP ${res.status}`);
  return res.json();
}

const wikiSearch = (name) => `https://en.wikipedia.org/w/index.php?go=Go&search=${encodeURIComponent(name)}`;

async function lookupWiki(t) {
  let qid;
  for (const stmt of [`P10585=${t.specieskey}`, `"P225=${t.name}"`]) {
    const r = await wikiApi('https://www.wikidata.org/w/api.php',
      { action: 'query', list: 'search', srsearch: `haswbstatement:${stmt}`, srlimit: 1 });
    qid = r.query.search[0]?.title;
    if (qid) break;
  }
  if (!qid) return { photo: null, wiki: null };
  const e = await wikiApi('https://www.wikidata.org/w/api.php',
    { action: 'wbgetentities', ids: qid, props: 'claims|sitelinks', sitefilter: 'enwiki' });
  const entity = e.entities[qid];
  const title = entity?.sitelinks?.enwiki?.title;
  const wiki = title ? `https://en.wikipedia.org/wiki/${encodeURIComponent(title.replaceAll(' ', '_'))}` : null;
  const file = entity?.claims?.P18?.[0]?.mainsnak?.datavalue?.value;
  if (!file) return { photo: null, wiki };
  const c = await wikiApi('https://commons.wikimedia.org/w/api.php',
    { action: 'query', titles: `File:${file}`, prop: 'imageinfo', iiprop: 'url|extmetadata', iiurlwidth: 320 });
  const ii = Object.values(c.query.pages)[0]?.imageinfo?.[0];
  if (!ii) return { photo: null, wiki };
  // Commons metadata is HTML: keep the text only
  const text = (h) => new DOMParser().parseFromString(h ?? '', 'text/html').body.textContent.trim();
  return {
    wiki,
    photo: {
      thumb: ii.thumburl, source: ii.descriptionurl,
      credit: text(ii.extmetadata.Artist?.value) || 'unknown', license: text(ii.extmetadata.LicenseShortName?.value),
    },
  };
}

async function showWiki(t) {
  const fig = $('photo'), img = fig.querySelector('img'), cap = fig.querySelector('figcaption');
  if (!t) return;
  const key = t.specieskey;
  const current = () => $('taxon').value === key;
  fig.dataset.state = 'loading';
  $('wiki').href = wikiSearch(t.name);
  if (!wikiInfo.has(key)) {
    // a failed lookup (e.g. offline) is forgotten, so it is retried next time
    wikiInfo.set(key, lookupWiki(t).catch(() => { wikiInfo.delete(key); return null; }));
  }
  const r = await wikiInfo.get(key);
  if (!current()) return; // another species selected meanwhile
  if (r?.wiki) $('wiki').href = r.wiki;
  const p = r?.photo;
  if (!p) { fig.dataset.state = 'none'; return; }
  img.onload = () => { if (current()) fig.dataset.state = 'ok'; };
  img.onerror = () => { if (current()) fig.dataset.state = 'none'; };
  Object.assign(img, { src: p.thumb, alt: t.name });
  const a = Object.assign(document.createElement('a'), { href: p.source, target: '_blank', rel: 'noopener' });
  a.textContent = `${p.credit}${p.license ? ` · ${p.license}` : ''}`;
  cap.replaceChildren('Photo: ', a);
  cap.title = a.textContent;
}

// First month with any presence for the loaded species (the data's first month if none).
function firstMonth() {
  const t = state.cells.reduce((m, c) => Math.min(m, c.times[0]), Infinity);
  return Number.isFinite(t) ? monthOf(t) : minMonth();
}

function render() {
  const { cells, t } = state;
  const h = halfLife();
  const by = $('colorBy').value;
  const flashOn = $('flash').checked;
  const alpha = new Float32Array(cells.length);
  const rgb = new Array(cells.length);
  const fresh = [], flashI = [];
  let shown = 0, reached = 0;
  cells.forEach((c, i) => {
    alpha[i] = alphaAt(c, t, h);
    if (alpha[i] > 0) {
      shown++;
      rgb[i] = cellColor(c, t, by);
      const f = flashOn ? flashAt(c, t, h) : 0;
      if (f > 0) { fresh.push(c); flashI.push(f); }
    }
    if (c.times[0] <= t) reached++;
  });
  Object.assign(state, { alpha, rgb, fresh, flashI });
  drawLayers();

  $('yearLabel').textContent = timeLabel(t);
  $('fadeLabel').textContent = fadeLabel(h);
  $('stats').textContent = `${shown.toLocaleString()} cells shown · ${reached.toLocaleString()} reached` +
    (fresh.length ? ` · ${fresh.length.toLocaleString()} new` : '');
  $('legend').innerHTML = legendHtml(by);
}

// Cells layer + flash layer for (re)appearing cells.
function drawLayers() {
  const k = (i) => state.flashI[i] ** 2;
  overlay.setProps({
    layers: [
      new PolygonLayer({
        id: 'cells',
        data: state.cells,
        getPolygon: (c) => outline(c.hex),
        getFillColor: (c, { index }) => state.alpha[index] ? [...state.rgb[index], Math.round(217 * state.alpha[index])] : [0, 0, 0, 0],
        updateTriggers: { getFillColor: [state.alpha] },
        stroked: false,
        extruded: false,
        pickable: true,
        visible: $('showCells').checked,
      }),
      state.fresh.length && new PolygonLayer({
        id: 'flash',
        data: state.fresh,
        getPolygon: (c) => flashOutline(c.hex),
        getFillColor: (c, { index }) => [255, 80, 0, Math.round(255 * k(index))],
        getLineColor: (c, { index }) => [255, 80, 0, Math.round(255 * k(index))],
        updateTriggers: { getFillColor: [state.flashI], getLineColor: [state.flashI] },
        lineWidthUnits: 'pixels',
        getLineWidth: 2,
        stroked: true,
        extruded: false,
      }),
      ...shownOverlays(),
      ...(frontLayer() ?? []),
      probeLayer(),
      regionLayer(),
    ],
  });
}

// Jump to a month (index) from slider, histogram or keys: shows the end of that month (all its
// presences), or its start when starting playback.
function setTime(m, { start = false } = {}) {
  state.t = (start ? m : m + 1 - 1e-4) / 12;
  syncMonth();
  render();
}
function syncMonth() {
  const m = Math.min(monthOf(state.t), maxMonth());
  if (m === state.month && $('year').value == m) return;
  state.month = m;
  $('year').value = m;
  drawHist();
}

// ---------- histogram above the slider ----------
// Records per month in the cell-years that pass the presence criteria, log scale. Records without
// a month are spread evenly over their year if "spread unknown dates" is on, else put in January
// (where the map shows them). Bars are placed under the slider thumb positions (thumb inset ≈
// half the thumb width). Behind them, light bars give the yearly totals (their own log scale).
const THUMB_HALF = 8;
let hist = new Float64Array(0);
let histYears = new Float64Array(0);

function computeHist() {
  hist = new Float64Array(maxMonth() - minMonth() + 1);
  const spread = $('spreadDates').checked;
  for (const d of state.presence) {
    const base = d.year * 12 - minMonth();
    const ms = Array.from(d.ms), ns = Array.from(d.ns);
    ms.forEach((m, i) => {
      if (m > 0) hist[base + m - 1] += ns[i];
      else if (spread) for (let k = 0; k < 12; k++) hist[base + k] += ns[i] / 12;
      else hist[base] += ns[i];
    });
  }
  histYears = new Float64Array(state.maxYear - state.minYear + 1);
  hist.forEach((v, i) => { histYears[Math.floor(i / 12)] += v; });
  drawHist();
}

function drawHist() {
  const c = $('hist');
  const dpr = window.devicePixelRatio || 1;
  const w = c.clientWidth, h = c.clientHeight;
  if (c.width !== w * dpr || c.height !== h * dpr) Object.assign(c, { width: w * dpr, height: h * dpr });
  const ctx = c.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const n = hist.length;
  if (!n) return;
  const max = Math.log1p(hist.reduce((a, b) => Math.max(a, b), 0)) || 1;
  const step = (w - 2 * THUMB_HALF) / Math.max(n - 1, 1);
  const bw = Math.max(1, step - 1);
  const cur = state.month - minMonth();
  // yearly totals behind, each spanning its 12 months
  const ymax = Math.log1p(histYears.reduce((a, b) => Math.max(a, b), 0)) || 1;
  const curYear = Math.floor(cur / 12);
  histYears.forEach((v, y) => {
    if (!v) return;
    const bh = Math.max(1, (Math.log1p(v) / ymax) * h);
    ctx.fillStyle = y === curYear ? 'rgba(232, 89, 12, 0.2)' : y < curYear ? 'rgba(0, 0, 0, 0.13)' : 'rgba(0, 0, 0, 0.07)';
    ctx.fillRect(THUMB_HALF + (y * 12 - 0.5) * step, h - bh, Math.max(1, 12 * step - 1), bh);
  });
  const bar = (i, colour, width) => {
    const bh = Math.max(1, (Math.log1p(hist[i]) / max) * h);
    ctx.fillStyle = colour;
    ctx.fillRect(THUMB_HALF + i * step - width / 2, h - bh, width, bh);
  };
  hist.forEach((v, i) => { if (v && i !== cur) bar(i, i < cur ? '#555' : '#bbb', bw); });
  // the current month on top, at least 2 px wide (months can be narrower than a pixel)
  if (hist[cur]) bar(cur, '#e8590c', Math.max(2, bw));
}

function histMonthAt(clientX) {
  const r = $('hist').getBoundingClientRect();
  const t = (clientX - r.left - THUMB_HALF) / (r.width - 2 * THUMB_HALF);
  return Math.round(minMonth() + Math.min(Math.max(t, 0), 1) * (maxMonth() - minMonth()));
}

// ---------- playback ----------
function stopPlay() {
  cancelAnimationFrame(state.raf);
  state.raf = null;
  $('play').textContent = '▶';
}

function togglePlay() {
  if (state.raf) return stopPlay();
  const end = state.maxYear + 1 - 1e-4;
  if (state.t >= end || state.month === minMonth()) setTime(firstMonth(), { start: true });
  $('play').textContent = '⏸';
  let last = performance.now();
  const tick = (now) => {
    state.t = Math.min(state.t + ((now - last) / 1000) * speed(), end);
    last = now;
    syncMonth();
    render();
    if (state.t >= end) return stopPlay();
    state.raf = requestAnimationFrame(tick);
  };
  state.raf = requestAnimationFrame(tick);
}

async function main() {
  const map = new maplibregl.Map({
    container: 'map',
    style: BASEMAP,
    center: [10, 35],
    zoom: 1.5,
  });
  const projection = () => document.querySelector('input[name=proj]:checked').value;
  for (const r of document.querySelectorAll('input[name=proj]')) r.onchange = () => setProjection(projection());
  // Backdrop slider: fades land, lakes and borders towards the plain ocean colour.
  // (Applied in 'style.load' too, where isStyleLoaded() can still be false, so no guard;
  // before that the layers don't exist yet and the call is skipped.)
  let styleReady = false;
  map.on('style.load', () => { styleReady = true; map.setProjection({ type: projection() }); setBackdrop(); });
  const setBackdrop = () => {
    const k = +$('backdrop').value / 100;
    $('backdropLabel').textContent = `${Math.round(k * 100)}%`;
    if (!styleReady) return;
    map.setPaintProperty('land', 'fill-opacity', k);
    map.setPaintProperty('lakes', 'fill-opacity', k);
    map.setPaintProperty('borders', 'line-opacity', k * BORDER_DIM);
  };
  $('backdrop').oninput = setBackdrop;
  // deck.gl overlay. Recreated on projection change: an existing overlay keeps the projection
  // it was created with (after globe → flat it still culled cells on the "back" of the globe).
  const makeOverlay = () => new MapboxOverlay({
    interleaved: true,
    layers: [],
    getTooltip: ({ object, index, layer }) => {
      const o = OVERLAYS[layer?.id.replace('-dots', '')];
      if (object && o) {
        const r = reachedAt(object);
        return `${o.info(object)}\n${r < NEVER ? `reached ${timeLabel(r)}` : 'not reached by this species'}`;
      }
      if (!object || layer?.id !== 'cells' || !state.alpha[index]) return null;
      const i = lastIdx(object.times, state.t);
      return `first ${object.first} · last ${object.years[i]} (${object.counts[i].toLocaleString()} records)\n${object.hex}`;
    },
  });
  overlay = makeOverlay();
  map.addControl(overlay);
  setProjection = (type) => {
    map.setProjection({ type });
    map.removeControl(overlay);
    overlay = makeOverlay();
    map.addControl(overlay);
    if (state.cells.length) drawLayers();
  };
  map.addControl(new maplibregl.NavigationControl(), 'bottom-right'); // top-right holds the Display panel
  // Shift+click jumps to the first record nearby; Shift+drag box zoom is off so they don't clash.
  map.boxZoom.disable();
  map.on('click', (e) => { if (e.originalEvent.shiftKey) probe(e.lngLat.lng, e.lngLat.lat); });

  conn = await initDb();
  presenceStmt = await conn.prepare(PRESENCE_SQL);

  // taxa.parquet: specieskey, name, vernacular[, group_name, group_vernacular]
  const taxa = rows(await conn.query(`
    SELECT t.* FROM 'taxa.parquet' t SEMI JOIN 'cell_month.parquet' c USING (specieskey)`));
  const esc = (x) => String(x).replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);
  const label = (t) => [t.vernacular && `${t.vernacular} —`, t.name, t.group_vernacular && `(${t.group_vernacular} sp.)`]
    .filter(Boolean).join(' ');
  // sections by category (order from config), within them by group and name
  taxa.sort((a, b) => (a.category_order ?? 1e9) - (b.category_order ?? 1e9)
    || (a.group_vernacular ?? '~').localeCompare(b.group_vernacular ?? '~') || label(a).localeCompare(label(b)));
  const sections = new Map();
  for (const t of taxa) {
    const c = t.category ?? 'Other';
    if (!sections.has(c)) sections.set(c, []);
    sections.get(c).push(`<option value="${esc(t.specieskey)}">${esc(label(t))}</option>`);
  }
  $('taxon').innerHTML = [...sections].map(([c, opts]) => `<optgroup label="${esc(c)} (${opts.length})">${opts.join('')}</optgroup>`).join('');
  state.taxa = new Map(taxa.map((t) => [t.specieskey, t]));

  const [range] = rows(await conn.query(`SELECT min(year)::INTEGER AS lo, max(year)::INTEGER AS hi FROM 'cell_month.parquet'`));
  Object.assign(state, { minYear: range.lo, maxYear: range.hi, month: range.lo * 12, t: range.lo });
  Object.assign($('year'), { min: minMonth(), max: maxMonth(), value: minMonth() });

  $('taxon').onchange = () => loadTaxon({ reset: true });
  for (const id of ['minRecords', 'minDays', 'minMonths']) $(id).onchange = () => loadTaxon();
  $('fade').oninput = () => render();
  $('flash').onchange = () => render();
  $('colorBy').onchange = () => render();
  $('palette').onchange = () => render();
  $('poiReached').onchange = () => drawLayers();
  $('fronts').onchange = syncFront;
  $('lossYears').onchange = syncFront;
  $('showCells').onchange = () => drawLayers();
  $('spreadDates').onchange = () => loadTaxon();
  $('frontFill').onchange = () => drawLayers();
  for (const c of document.querySelectorAll('.overlay')) c.onchange = () => drawLayers();
  $('year').oninput = (e) => setTime(+e.target.value);
  $('speed').oninput = syncSpeed;
  syncSpeed();
  // after the controls' own handlers (bubbling): section summaries and dependent options
  for (const ev of ['input', 'change']) $('display').addEventListener(ev, syncSettings);
  syncSettings();
  // blur after a click so Space doesn't also "press" the focused button (double toggle)
  $('play').onclick = (e) => { togglePlay(); e.currentTarget.blur(); };
  // Keyboard: Space = play/pause, ←/→ = one month back/forward (with Shift: one year), whatever has the focus: caught
  // in the capture phase and cancelled, so sliders, dropdowns, checkboxes and buttons don't also
  // act on these keys. (An open dropdown list gets its keys before the page does.)
  document.addEventListener('keydown', (e) => {
    if (e.altKey || e.ctrlKey || e.metaKey) return;
    if (e.key === ' ') { if (!e.repeat) togglePlay(); }
    else if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      const m = state.month + (e.key === 'ArrowRight' ? 1 : -1) * (e.shiftKey ? 12 : 1);
      setTime(Math.min(Math.max(m, minMonth()), maxMonth()));
    } else return;
    e.preventDefault();
    e.stopPropagation();
  }, true);
  $('hist').onclick = (e) => setTime(histMonthAt(e.clientX));
  $('hist').onmousemove = (e) => {
    const m = histMonthAt(e.clientX);
    const n = Math.round(hist[m - minMonth()] ?? 0);
    const ny = Math.round(histYears[Math.floor((m - minMonth()) / 12)] ?? 0);
    $('hist').title = `${monthLabel(m)}: ${n.toLocaleString()} records · ${Math.floor(m / 12)}: ${ny.toLocaleString()}` +
      ' (in cells meeting the criteria)';
  };
  window.addEventListener('resize', drawHist);

  await loadEws();
  loadProvenance();
  await loadTaxon();
}

main().catch((e) => { console.error(e); status(`Error: ${e.message}`); });
