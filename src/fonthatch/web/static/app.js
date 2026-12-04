/* FontHatch browser UI.
 *
 * The server does all the geometry (fonthatch.core, unchanged); this file
 * holds the settings, asks for renders, and turns the returned SVG into an
 * inspectable preview: real pen width, stroke order, pen-up travel, and a
 * time-accurate plot replay. Settings are in millimetres throughout; the
 * server converts to px.
 */
'use strict';

const PX_PER_MM = 96 / 25.4;
const SVG_NS = 'http://www.w3.org/2000/svg';
const STORE_KEY = 'fonthatch.web.v1';
const MACHINE_DEFAULTS = { draw: 40, travel: 120, lift: 0.25, accel: 1000 };

// Seconds to cover `mm` at top speed `speed` (mm/s) with acceleration
// `accel` (mm/s²): a trapezoidal speed profile, or a triangular one when the
// move is too short to reach top speed. Short moves dominate dense fills, so
// ignoring this made the estimate run well short.
function moveTime(mm, speed, accel) {
  if (mm <= 0) return 0;
  if (!(accel > 0)) return mm / speed;
  const ramp = (speed * speed) / accel;
  return mm >= ramp ? mm / speed + speed / accel : 2 * Math.sqrt(mm / accel);
}
const OCCULT_DEFAULTS = { enabled: false, ignore_layers: false, across_layers: false, keep_occulted: false };

const FILL_TEXT = {
  spiraling: 'One continuous spiral from the edge inward. Solid ink with very few pen lifts.',
  concentric: 'Evenly spaced rings that follow the outline. The gaps are part of the look.',
  lines: 'Straight parallel lines at an angle.',
  crosshatch: 'Two sets of lines crossed at right angles.',
  zigzag: 'Back-and-forth rows that keep the pen down, even through branching letters.',
  glyph_fill: 'Traces the outline, then fills only what it couldn’t reach. Best for small text.',
};
const PATTERN_FILLS = ['lines', 'crosshatch', 'concentric'];
const COVERAGE_FILLS = ['spiraling', 'zigzag', 'glyph_fill'];
const ANGLE_FILLS = ['lines', 'crosshatch', 'zigzag'];

// --- tiny DOM helpers --------------------------------------------------------

const $ = (sel, root = document) => root.querySelector(sel);

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') el.className = value;
    else if (key.startsWith('on') && typeof value === 'function') el.addEventListener(key.slice(2), value);
    else if (key in el && typeof value !== 'string') el[key] = value;
    else el.setAttribute(key, value === true ? '' : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

function svgEl(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
  return el;
}

function icon(paths, cls = '') {
  const el = svgEl('svg', { viewBox: '0 0 20 20', class: cls });
  el.innerHTML = paths;
  return el;
}

const EYE = '<path d="M2.5 10s2.8-5 7.5-5 7.5 5 7.5 5-2.8 5-7.5 5-7.5-5-7.5-5z"/><circle cx="10" cy="10" r="2.2"/>';
const EYE_OFF = '<path d="M3 3l14 14M8 5.3A7.6 7.6 0 0 1 10 5c4.7 0 7.5 5 7.5 5a13 13 0 0 1-2 2.6M5.3 6.7A13 13 0 0 0 2.5 10s2.8 5 7.5 5a7 7 0 0 0 3-.7"/>';

const clamp = (v, lo, hi) => Math.min(Math.max(v, lo), hi);
const clone = (v) => JSON.parse(JSON.stringify(v));

function parseNumber(text) {
  if (typeof text === 'number') return Number.isFinite(text) ? text : null;
  const value = parseFloat(String(text).trim().replace(',', '.'));
  return Number.isFinite(value) ? value : null;
}

function fmt(value, digits = 2) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '';
  return String(Number(value.toFixed(digits)));
}

function fmtLength(mm) {
  if (mm >= 1000) return `${(mm / 1000).toFixed(mm >= 10000 ? 1 : 2)} m`;
  if (mm >= 10) return `${(mm / 10).toFixed(1)} cm`;
  return `${mm.toFixed(1)} mm`;
}

function fmtDuration(seconds) {
  if (!Number.isFinite(seconds)) return '–';
  const s = Math.round(seconds);
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min ${String(s % 60).padStart(2, '0')} s`;
  return `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, '0')} min`;
}

function fmtClock(seconds) {
  const s = Math.max(0, Math.round(seconds));
  const hh = Math.floor(s / 3600);
  const mm = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, '0');
  return hh ? `${hh}:${String(mm).padStart(2, '0')}:${ss}` : `${mm}:${ss}`;
}

const plural = (n, one, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`;

// --- state -------------------------------------------------------------------

const state = {
  meta: null,
  doc: null,
  // The open project: { path (null for a dropped file), name, saved: projectKey() when last saved }.
  project: null,
  svg: null,
  defaults: null,
  layers: {},
  occult: { ...OCCULT_DEFAULTS },
  selected: 0,
  hover: null,
  hiddenLayers: new Set(),
  view: { mode: 'ink', source: false, dim: false, travel: false, ink: '#1d2b64' },
  machine: { ...MACHINE_DEFAULTS },
  live: true,
  theme: null,
  zoom: 1, panX: 0, panY: 0, userMoved: false,
  history: [], future: [], lastRecord: { key: null, at: 0 },
  render: { seq: 0, controller: null, busy: false, dirty: false, elapsed: null, error: null },
  strokes: [],
  stats: null,
  layerStrokes: {},
  plot: { playing: false, t: 0, total: 0, speed: 60, cursor: 0, timeline: [], raf: 0, last: 0 },
};

function loadPrefs() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORE_KEY) || '{}');
    if (saved.defaults && typeof saved.defaults === 'object') state.defaults = saved.defaults;
    if (saved.occult) state.occult = { ...OCCULT_DEFAULTS, ...saved.occult };
    if (saved.view) state.view = { ...state.view, ...saved.view, mode: saved.view.mode === 'plot' ? 'ink' : saved.view.mode || 'ink' };
    if (saved.machine) state.machine = { ...MACHINE_DEFAULTS, ...saved.machine };
    if (typeof saved.live === 'boolean') state.live = saved.live;
    if (saved.theme === 'light' || saved.theme === 'dark') state.theme = saved.theme;
  } catch { /* storage unavailable or corrupt: start fresh */ }
}

function savePrefs() {
  try {
    localStorage.setItem(STORE_KEY, JSON.stringify({
      defaults: state.defaults, occult: state.occult, view: state.view,
      machine: state.machine, live: state.live, theme: state.theme,
    }));
  } catch { /* private mode etc. */ }
  updateDocTitle(); // every settings change passes through here
}

// --- server ------------------------------------------------------------------

async function api(path, { method = 'GET', body, json, signal } = {}) {
  const init = { method, signal, headers: {} };
  if (json !== undefined) {
    init.body = JSON.stringify(json);
    init.headers['Content-Type'] = 'application/json';
  } else if (body !== undefined) {
    init.body = body;
    init.headers['Content-Type'] = 'application/octet-stream';
  }
  let res;
  try {
    res = await fetch(path, init);
  } catch (err) {
    if (err.name === 'AbortError') throw err;
    const e = new Error('Can’t reach the FontHatch server. Is fonthatch-web still running?');
    e.status = 0;
    throw e;
  }
  const type = res.headers.get('content-type') || '';
  if (!res.ok) {
    let message = `The server answered ${res.status}.`;
    if (type.includes('json')) {
      try { message = (await res.json()).error || message; } catch { /* keep default */ }
    }
    const e = new Error(message);
    e.status = res.status;
    throw e;
  }
  return type.includes('json') ? res.json() : res.text();
}

// --- settings: target resolution, history -------------------------------------

// A layer's own settings hold only what differs from the shared ones, so a
// later change to a shared setting still reaches every layer that didn't
// change that particular setting itself.
function layerParams(id) {
  return state.layers[id] ? { ...state.defaults, ...state.layers[id] } : state.defaults;
}

function current() {
  return state.selected ? layerParams(state.selected) : state.defaults;
}

// Drops `keys` from the selected layer's own settings, so it follows the
// shared ones for them again.
function useSharedFor(keys) {
  const own = state.layers[state.selected];
  if (!state.selected || !own || !keys.some((k) => k in own)) return;
  record();
  const rest = { ...own };
  for (const k of keys) delete rest[k];
  state.layers = { ...state.layers, [state.selected]: rest };
  settingsChanged();
}

// Keeps only the entries of `settings` that differ from the shared ones.
function ownSettings(settings) {
  return Object.fromEntries(Object.entries(settings || {}).filter(([k, v]) => v !== state.defaults[k]));
}

// A layer is hatched, and replaced in the export, once it has an entry in
// state.layers: its own settings, possibly none (hatched with the shared
// ones). Every other layer is exported exactly as it is in the file.
function isHatched(id) {
  return Object.prototype.hasOwnProperty.call(state.layers, id);
}

function snapshot() {
  return clone({ defaults: state.defaults, layers: state.layers, occult: state.occult, textEdits: state.textEdits });
}

function record(coalesceKey = null) {
  const now = performance.now();
  if (coalesceKey && coalesceKey === state.lastRecord.key && now - state.lastRecord.at < 900) {
    state.lastRecord.at = now;
    return;
  }
  state.history.push(snapshot());
  if (state.history.length > 120) state.history.shift();
  state.future = [];
  state.lastRecord = { key: coalesceKey, at: now };
  updateHistoryButtons();
}

function restore(snap) {
  const textChanged = JSON.stringify(snap.textEdits || []) !== JSON.stringify(state.textEdits);
  state.defaults = snap.defaults;
  state.layers = snap.layers;
  state.occult = snap.occult;
  state.textEdits = snap.textEdits || [];
  state.lastRecord = { key: null, at: 0 };
  settingsChanged();
  if (textChanged) textEditsRestored();
}

function undo() {
  if (!state.history.length) return;
  state.future.push(snapshot());
  restore(state.history.pop());
  updateHistoryButtons();
}

function redo() {
  if (!state.future.length) return;
  state.history.push(snapshot());
  restore(state.future.pop());
  updateHistoryButtons();
}

function updateHistoryButtons() {
  $('#undoBtn').disabled = !state.history.length;
  $('#redoBtn').disabled = !state.future.length;
}

function setParam(key, value, { coalesce = false } = {}) {
  const cur = current();
  if (cur[key] === value) return;
  record(coalesce ? `param:${state.selected}:${key}` : null);
  if (state.selected === 0) {
    state.defaults = { ...state.defaults, [key]: value };
  } else {
    // Changing anything on a layer hatches it; a value equal to the shared
    // one isn't stored, but the layer stays hatched.
    state.layers = { ...state.layers, [state.selected]: ownSettings({ ...state.layers[state.selected], [key]: value }) };
  }
  settingsChanged();
}

function setOccult(key, value) {
  if (state.occult[key] === value) return;
  record();
  state.occult = { ...state.occult, [key]: value };
  settingsChanged();
}

// Hatch the selected layer (with the shared settings until it gets its
// own), or stop hatching it so it's exported as it is in the file.
function setHatched(on) {
  const id = state.selected;
  if (!id || isHatched(id) === on) return;
  record();
  const layers = { ...state.layers };
  if (on) layers[id] = {}; else delete layers[id];
  state.layers = layers;
  settingsChanged();
}

function resetToShared() {
  const id = state.selected;
  if (!id || !Object.keys(state.layers[id] || {}).length) return;
  record();
  state.layers = { ...state.layers, [id]: {} };
  settingsChanged();
}

function settingsChanged() {
  syncInspector();
  renderLayers();
  savePrefs();
  scheduleRender();
}

function select(id) {
  if (state.selected === id) return;
  state.selected = id;
  state.lastRecord = { key: null, at: 0 };
  renderLayers();
  syncInspector();
  drawOverlay();
}

// --- documents -----------------------------------------------------------------

async function openFile(file) {
  if (!file) return;
  const lower = file.name.toLowerCase();
  if (/\.(ttf|otf|ttc|otc)$/.test(lower)) return uploadFont(file);
  if (lower.endsWith('.fonthatch')) return openProjectFile(file);
  if (!lower.endsWith('.svg') && file.type !== 'image/svg+xml') {
    toast(`${file.name} isn’t an SVG file.`, 'error');
    return;
  }
  const limit = (state.meta?.limits?.svg_mb || 25) * 1024 * 1024;
  if (file.size > limit) {
    toast(`${file.name} is larger than ${state.meta.limits.svg_mb} MB.`, 'error');
    return;
  }
  await openDocument(file.name, await file.arrayBuffer());
}

async function openDocument(name, buffer) {
  setBusy(true, 'Reading the file…');
  try {
    adoptDocument(await api(`/api/documents?name=${encodeURIComponent(name)}`, { method: 'POST', body: buffer }));
  } catch (err) {
    toast(err.message, 'error');
    setBusy(false);
  }
}

// Shows a document the server just opened. `setup` runs once the previous
// document's state is cleared and before the first render, to apply a
// project's settings; without it the document isn't part of a project.
function adoptDocument(desc, setup = null) {
  const previous = state.doc;
  state.doc = desc;
  state.project = null;
  state.textEdits = [];
  state.layers = {};
  state.selected = 0;
  state.hover = null;
  state.hiddenLayers = new Set();
  state.history = [];
  state.future = [];
  state.userMoved = false;
  state.svg = null;
  state.strokes = [];
  state.stats = null;
  state.layerStrokes = {};
  stopPlot();
  $('#artboard').replaceChildren();
  $('#app').dataset.state = 'doc';
  $('#docTitle').hidden = false;
  $('#newBtn').hidden = false;
  $('#docSize').textContent = `${fmt(desc.size_mm[0], 1)} × ${fmt(desc.size_mm[1], 1)} mm`;
  $('#exportBtn').disabled = false;
  setup?.(desc);
  textDocumentAdopted(desc);
  updateDocTitle();
  updateHistoryButtons();
  applyView();
  renderLayers();
  renderFonts();
  syncInspector();
  renderStats();
  for (const warning of desc.warnings) toast(warning);
  if (previous && previous.id !== desc.id) api(`/api/documents/${previous.id}`, { method: 'DELETE' }).catch(() => {});
  runRender();
}

// Closes the open file (and project) and goes back to the start screen,
// ready for a new project. Asks first if the project has unsaved changes.
function newProject() {
  if (!state.doc) return;
  if (projectEdited() && !window.confirm(`${state.project.name.replace(PROJECT_EXT, '')} has changes that aren’t saved. Close it anyway?`)) return;
  const previous = state.doc;
  clearTimeout(renderTimer);
  state.render.controller?.abort();
  state.render.seq += 1;
  state.render.dirty = false;
  state.render.error = null;
  state.render.elapsed = null;
  setBusy(false);
  stopPlot();
  closeMachinePopover();
  state.doc = null;
  state.project = null;
  state.layers = {};
  state.selected = 0;
  state.hover = null;
  state.hiddenLayers = new Set();
  state.history = [];
  state.future = [];
  state.userMoved = false;
  state.svg = null;
  state.strokes = [];
  state.stats = null;
  state.layerStrokes = {};
  textDocumentClosed();
  $('#artboard').replaceChildren();
  const stage = $('#stage');
  stage.classList.remove('slow', 'panning', 'can-select');
  for (const prop of ['backgroundImage', 'backgroundSize', 'backgroundPosition']) stage.style[prop] = '';
  $('#app').dataset.state = 'empty';
  $('#docTitle').hidden = true;
  $('#newBtn').hidden = true;
  $('#layersAside').textContent = '';
  $('#exportBtn').disabled = true;
  $('#saveProjectBtn').disabled = true;
  document.title = 'FontHatch';
  updateHistoryButtons();
  renderLayers();
  renderFonts();
  syncInspector();
  renderStats();
  updateRenderState();
  api(`/api/documents/${previous.id}`, { method: 'DELETE' }).catch(() => {});
}

async function refreshDocument() {
  if (!state.doc) return;
  try {
    const desc = await api(`/api/documents/${state.doc.id}`);
    state.doc = desc;
    renderLayers();
    renderFonts();
    textFontsChanged();
    runRender();
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function loadSample() {
  try {
    const res = await fetch('/static/sample.svg');
    await openDocument('fonthatch-sample.svg', await res.arrayBuffer());
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function uploadFont(file) {
  const limit = (state.meta?.limits?.font_mb || 40) * 1024 * 1024;
  if (file.size > limit) {
    toast('That font file is too large.', 'error');
    return;
  }
  setBusy(true, `Installing ${file.name}…`);
  try {
    const res = await api(`/api/fonts?name=${encodeURIComponent(file.name)}`, { method: 'POST', body: await file.arrayBuffer() });
    const families = res.families.length ? res.families.join(', ') : file.name;
    toast(`Installed ${families} for this session.`);
    await refreshDocument();
  } catch (err) {
    toast(err.message, 'error');
    setBusy(false);
  }
}

function payload() {
  const layers = {};
  for (const layer of state.doc?.layers || []) {
    if (state.layers[layer.id]) layers[layer.id] = state.layers[layer.id];
  }
  return { defaults: state.defaults, layers, occult: state.occult };
}

async function exportSvg() {
  if (!state.doc) return;
  const button = $('#exportBtn');
  button.disabled = true;
  const previous = button.textContent;
  button.textContent = 'Exporting…';
  try {
    const text = await api(`/api/documents/${state.doc.id}/export`, { method: 'POST', json: payload() });
    const stem = state.doc.name.replace(/\.svg$/i, '');
    const saved = await download(`${stem}_hatched.svg`, text, 'image/svg+xml');
    if (saved === null) return;
    const where = typeof saved === 'string' ? saved.split('/').pop() : `${stem}_hatched.svg`;
    toast(state.occult.enabled
      ? `Exported ${where}, flattened to lines for hidden-line removal.`
      : `Exported ${where}.`);
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    button.disabled = false;
    button.textContent = previous;
  }
}

// In the desktop app a WebKit view can't download a blob, so the server
// saves through a native Save dialog instead (`native_save` in /api/meta).
// Resolves to the saved path there (null if cancelled); in a browser, to
// true once the download has been started.
async function download(name, text, type) {
  if (state.meta?.native_save) {
    const res = await api(`/api/save?name=${encodeURIComponent(name)}`, { method: 'POST', body: text });
    return res.path;
  }
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = h('a', { href: url, download: name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
  return true;
}

// --- rendering -------------------------------------------------------------------

let renderTimer = 0;

function scheduleRender(delay = 260) {
  if (!state.doc) return;
  // The Text studio doesn't show the plot: render when going back to it.
  if (state.studio === 'text') { state.text.plotStale = true; return; }
  state.render.dirty = true;
  clearTimeout(renderTimer);
  if (state.live) renderTimer = setTimeout(runRender, delay);
  updateRenderState();
}

async function runRender() {
  if (!state.doc) return;
  clearTimeout(renderTimer);
  state.render.controller?.abort();
  const controller = new AbortController();
  state.render.controller = controller;
  const seq = ++state.render.seq;
  state.render.dirty = false;
  setBusy(true);
  try {
    const res = await api(`/api/documents/${state.doc.id}/render`, { method: 'POST', json: payload(), signal: controller.signal });
    if (seq !== state.render.seq) return;
    state.render.elapsed = res.elapsed_ms;
    state.render.error = null;
    mountSvg(res.svg);
  } catch (err) {
    if (err.name === 'AbortError' || err.status === 409 || seq !== state.render.seq) return;
    state.render.error = err.message;
    toast(err.message, 'error');
  } finally {
    if (seq === state.render.seq) setBusy(false);
  }
}

// A render that runs past a second dims the preview and says so on it,
// with the time so far, rather than only in the status bar.
let slowTimer = 0;
function setBusy(busy, label) {
  state.render.busy = busy;
  state.render.busyLabel = label || null;
  $('#progress').hidden = !busy;
  clearInterval(slowTimer);
  const stage = $('#stage');
  const pill = $('#stageBusy');
  if (busy) {
    const since = performance.now();
    slowTimer = setInterval(() => {
      const seconds = (performance.now() - since) / 1000;
      if (seconds < 1) return;
      stage.classList.add('slow');
      pill.hidden = false;
      pill.textContent = `${label || 'Rendering…'} ${seconds.toFixed(1)} s`;
    }, 100);
  } else {
    stage.classList.remove('slow');
    pill.hidden = true;
  }
  updateRenderState();
}

function updateRenderState() {
  const el = $('#renderState');
  const r = state.render;
  el.className = 'render-state';
  let text = '';
  if (r.busy) {
    el.classList.add('busy');
    text = r.busyLabel || 'Rendering…';
  } else if (r.error) {
    el.classList.add('error');
    text = 'Render failed. Check the settings, or look at the server’s terminal.';
  } else if (r.dirty && !state.live) {
    text = 'Settings changed';
  } else if (r.elapsed !== null) {
    text = `Rendered in ${r.elapsed < 1000 ? `${r.elapsed} ms` : `${(r.elapsed / 1000).toFixed(1)} s`}`;
  }
  el.textContent = text;
  $('#renderNowBtn').hidden = state.live || !state.doc;
  $('#renderNowBtn').disabled = r.busy;
}

function sanitize(root) {
  for (const el of root.querySelectorAll('script, foreignObject, iframe, object, embed')) el.remove();
  for (const el of [root, ...root.querySelectorAll('*')]) {
    for (const attr of [...el.attributes]) {
      const name = attr.name.toLowerCase();
      if (name.startsWith('on')) el.removeAttribute(attr.name);
      else if ((name === 'href' || name.endsWith(':href')) && /^\s*javascript:/i.test(attr.value)) el.removeAttribute(attr.name);
    }
  }
}

function mountSvg(text) {
  const parsed = new DOMParser().parseFromString(text, 'image/svg+xml');
  if (parsed.querySelector('parsererror')) {
    toast('The server returned an SVG the browser can’t display.', 'error');
    return;
  }
  sanitize(parsed.documentElement);
  const svg = document.importNode(parsed.documentElement, true);
  svg.removeAttribute('width');
  svg.removeAttribute('height');
  if (!svg.getAttribute('viewBox')) svg.setAttribute('viewBox', state.doc.viewbox.join(' '));
  const wasPlotting = state.view.mode === 'plot';
  if (wasPlotting) stopPlot();
  $('#artboard').replaceChildren(svg);
  state.svg = svg;
  collectStrokes();
  computeStats();
  if (!state.userMoved) fit(); else layoutArtboard();
  applyView();
  drawOverlay();
  renderLayers();
}

// --- strokes, stats ----------------------------------------------------------------

function parsePoints(el) {
  const tag = el.localName;
  const nums = (s) => (s.match(/-?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?/gi) || []).map(Number);
  if (tag === 'polyline' || tag === 'polygon') {
    const n = nums(el.getAttribute('points') || '');
    const pts = [];
    for (let i = 0; i + 1 < n.length; i += 2) pts.push([n[i], n[i + 1]]);
    if (tag === 'polygon' && pts.length > 2) pts.push(pts[0]);
    return pts;
  }
  if (tag === 'line') {
    const g = (a) => parseFloat(el.getAttribute(a) || '0');
    return [[g('x1'), g('y1')], [g('x2'), g('y2')]];
  }
  if (tag === 'path') return parsePath(el.getAttribute('d') || '');
  return [];
}

function parsePath(d) {
  const tokens = d.match(/[MLHVZmlhvz]|-?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?/gi) || [];
  const pts = [];
  let cmd = 'M', x = 0, y = 0, start = null, i = 0;
  while (i < tokens.length) {
    if (/[a-z]/i.test(tokens[i])) {
      cmd = tokens[i++];
      if (cmd === 'Z' || cmd === 'z') {
        if (start) { pts.push([...start]); x = start[0]; y = start[1]; }
        continue;
      }
    }
    const rel = cmd === cmd.toLowerCase();
    const up = cmd.toUpperCase();
    if (up === 'H') { x = (rel ? x : 0) + Number(tokens[i++]); }
    else if (up === 'V') { y = (rel ? y : 0) + Number(tokens[i++]); }
    else {
      const nx = Number(tokens[i++]);
      const ny = Number(tokens[i++]);
      x = rel ? x + nx : nx;
      y = rel ? y + ny : ny;
    }
    if (!Number.isFinite(x) || !Number.isFinite(y)) break;
    pts.push([x, y]);
    if (up === 'M') { start = [x, y]; cmd = rel ? 'l' : 'L'; }
  }
  return pts;
}

function collectStrokes() {
  const strokes = [];
  for (const g of state.svg.querySelectorAll('[data-fh-kind]')) {
    const kind = g.getAttribute('data-fh-kind');
    const layer = Number(g.getAttribute('data-fh-layer'));
    for (const el of g.querySelectorAll('polyline, polygon, path, line')) {
      const pts = parsePoints(el);
      if (pts.length < 2) continue;
      const cum = [0];
      let len = 0;
      for (let k = 1; k < pts.length; k++) {
        len += Math.hypot(pts[k][0] - pts[k - 1][0], pts[k][1] - pts[k - 1][1]);
        cum.push(len);
      }
      strokes.push({ el, g, pts, cum, len, kind, layer });
    }
  }
  state.strokes = strokes;
}

function computeStats() {
  const m = state.machine;
  let drawn = 0, travel = 0, count = 0, seconds = 0, prev = null;
  const perLayer = {};
  for (const st of state.strokes) {
    if (st.kind === 'occulted') continue;
    count += 1;
    drawn += st.len;
    perLayer[st.layer] = (perLayer[st.layer] || 0) + 1;
    const hop = prev ? Math.hypot(st.pts[0][0] - prev[0], st.pts[0][1] - prev[1]) : 0;
    travel += hop;
    seconds += moveTime(st.len / PX_PER_MM, m.draw, m.accel) + moveTime(hop / PX_PER_MM, m.travel, m.accel) + m.lift;
    prev = st.pts[st.pts.length - 1];
  }
  const drawnMM = drawn / PX_PER_MM;
  const travelMM = travel / PX_PER_MM;
  state.stats = { count, drawnMM, travelMM, seconds };
  state.layerStrokes = perLayer;
  renderStats();
}

function renderStats() {
  const s = state.stats;
  const set = (id, value) => { $(`#${id} b`).textContent = value; };
  set('statStrokes', s ? s.count.toLocaleString() : '–');
  set('statDrawn', s ? fmtLength(s.drawnMM) : '–');
  set('statTravel', s ? fmtLength(s.travelMM) : '–');
  set('statTime', s ? `≈ ${fmtDuration(s.seconds)}` : '–');
}

// --- view: ink / paths / plot ---------------------------------------------------------

function applyView() {
  const board = $('#artboard');
  const view = state.view;
  board.dataset.view = view.mode;
  board.classList.toggle('dim', view.dim);
  board.classList.toggle('show-source', view.source);
  for (const button of document.querySelectorAll('#viewSeg button')) {
    button.setAttribute('aria-checked', String(button.dataset.view === view.mode));
  }
  $('#sourceToggle').setAttribute('aria-pressed', String(view.source));
  $('#dimToggle').setAttribute('aria-pressed', String(view.dim));
  $('#travelToggle').setAttribute('aria-pressed', String(view.travel));
  $('#travelToggle').hidden = view.mode !== 'paths';
  $('#inkSelect').value = view.ink;
  const swatch = $('#inkSwatch');
  swatch.classList.toggle('layer-colors', view.ink === 'layer');
  swatch.style.background = view.ink === 'layer' ? '' : view.ink;
  $('.swatch-picker').hidden = view.mode === 'paths';

  if (!state.svg) return;
  const svg = state.svg;
  for (const el of svg.querySelectorAll('[data-fh-original]')) el.style.display = view.source ? 'inline' : 'none';
  for (const g of svg.querySelectorAll('[data-fh-kind]')) {
    const layer = Number(g.getAttribute('data-fh-layer'));
    g.style.display = state.hiddenLayers.has(layer) ? 'none' : '';
    const kind = g.getAttribute('data-fh-kind');
    // A layer with its own pen colour always previews in it, as exported;
    // the Ink colour only tints the ones left on Automatic.
    const tint = view.mode !== 'paths' && view.ink !== 'layer' && kind !== 'occulted' && !assignedColor(layer, kind);
    g.style.stroke = tint ? view.ink : '';
  }
  const n = state.strokes.length;
  state.strokes.forEach((st, i) => {
    st.el.style.stroke = view.mode === 'paths' ? `hsl(${Math.round(222 - (i / Math.max(n - 1, 1)) * 222)} 78% 44%)` : '';
  });
  for (const el of svg.querySelectorAll('.fh-travel')) el.remove();
  if (view.mode === 'paths' && view.travel) drawTravel();

  if (view.mode === 'plot') enterPlot(); else exitPlot();
}

// Every pen-up move in drawing order, including the ones from one layer to
// the next, which is what the travel total counts. Every generated group's
// transform maps its strokes to the same place in the document, so one
// overlay group can carry all the moves.
function drawTravel() {
  const strokes = state.strokes.filter((st) => st.kind !== 'occulted' && !state.hiddenLayers.has(st.layer));
  if (strokes.length < 2) return;
  let d = '';
  for (let i = 1; i < strokes.length; i++) {
    const a = strokes[i - 1].pts[strokes[i - 1].pts.length - 1];
    const b = strokes[i].pts[0];
    if (Math.hypot(b[0] - a[0], b[1] - a[1]) > 0.01) d += `M${a[0]} ${a[1]}L${b[0]} ${b[1]}`;
  }
  if (!d) return;
  // Beside the first stroke's group, in the same parent and with the same
  // transform, so the moves are in the strokes' own coordinates.
  const first = strokes[0].g;
  const transform = first.getAttribute('transform');
  const group = svgEl('g', transform ? { class: 'fh-travel', transform } : { class: 'fh-travel' });
  group.append(svgEl('path', { d }));
  first.parentNode.append(group);
}

function setViewMode(mode) {
  if (state.view.mode === mode) return;
  state.view = { ...state.view, mode };
  savePrefs();
  applyView();
}

function toggleView(key) {
  state.view = { ...state.view, [key]: !state.view[key] };
  savePrefs();
  applyView();
}

// Plot replay: every stroke gets a start/end time from the machine speeds,
// in drawing order, and the preview reveals them up to the playhead.

function buildTimeline() {
  const m = state.machine;
  let t = 0, prev = null;
  const timeline = [];
  for (const st of state.strokes) {
    if (st.kind === 'occulted' || state.hiddenLayers.has(st.layer)) continue;
    const travel = prev ? Math.hypot(st.pts[0][0] - prev[0], st.pts[0][1] - prev[1]) / PX_PER_MM : 0;
    t += moveTime(travel, m.travel, m.accel) + m.lift;
    const start = t;
    t += moveTime(st.len / PX_PER_MM, m.draw, m.accel);
    timeline.push({ st, start, end: t });
    prev = st.pts[st.pts.length - 1];
  }
  state.plot.timeline = timeline;
  state.plot.total = t;
}

function enterPlot() {
  const plot = state.plot;
  buildTimeline();
  for (const { st } of plot.timeline) {
    st.el.style.visibility = 'hidden';
    st.el.style.strokeDasharray = '';
    st.el.style.strokeDashoffset = '';
  }
  plot.cursor = 0;
  $('#player').hidden = false;
  if (plot.t <= 0 || plot.t >= plot.total) plot.t = plot.total;
  setPlotTime(Math.min(plot.t, plot.total));
}

function exitPlot() {
  stopPlot();
  $('#player').hidden = true;
  $('#penHead').hidden = true;
  for (const st of state.strokes) {
    st.el.style.visibility = '';
    st.el.style.strokeDasharray = '';
    st.el.style.strokeDashoffset = '';
  }
}

function strokeState(entry, mode, fraction = 0) {
  const el = entry.st.el;
  if (mode === 'full') {
    el.style.visibility = '';
    el.style.strokeDasharray = '';
    el.style.strokeDashoffset = '';
  } else if (mode === 'hidden') {
    el.style.visibility = 'hidden';
  } else {
    const len = entry.st.len;
    el.style.visibility = '';
    el.style.strokeDasharray = `${len} ${len + 1}`;
    el.style.strokeDashoffset = String(len * (1 - fraction));
  }
}

function setPlotTime(t) {
  const plot = state.plot;
  const tl = plot.timeline;
  plot.t = clamp(t, 0, plot.total);
  let lo = 0, hi = tl.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (tl[mid].end <= plot.t) lo = mid + 1; else hi = mid;
  }
  const k = lo;
  const from = Math.min(plot.cursor, k);
  const to = Math.min(Math.max(plot.cursor, k), tl.length - 1);
  for (let i = from; i <= to; i++) {
    if (i < k) strokeState(tl[i], 'full');
    else if (i === k) {
      const e = tl[i];
      const f = e.end > e.start ? (plot.t - e.start) / (e.end - e.start) : 0;
      if (f > 0) strokeState(e, 'partial', clamp(f, 0, 1)); else strokeState(e, 'hidden');
    } else strokeState(tl[i], 'hidden');
  }
  plot.cursor = k;
  $('#scrubber').value = plot.total ? Math.round((plot.t / plot.total) * 1000) : 0;
  $('#playerTime').textContent = `${fmtClock(plot.t)} / ${fmtClock(plot.total)}`;
  positionPenHead();
}

function positionPenHead() {
  const head = $('#penHead');
  const plot = state.plot;
  if (state.view.mode !== 'plot' || !plot.timeline.length || plot.t >= plot.total) {
    head.hidden = true;
    return;
  }
  const entry = plot.timeline[Math.min(plot.cursor, plot.timeline.length - 1)];
  const st = entry.st;
  let point;
  if (plot.t < entry.start) {
    point = st.pts[0];
  } else {
    const target = st.len * clamp((plot.t - entry.start) / Math.max(entry.end - entry.start, 1e-9), 0, 1);
    let i = 1;
    while (i < st.cum.length - 1 && st.cum[i] < target) i++;
    const seg = st.cum[i] - st.cum[i - 1] || 1;
    const f = clamp((target - st.cum[i - 1]) / seg, 0, 1);
    point = [st.pts[i - 1][0] + (st.pts[i][0] - st.pts[i - 1][0]) * f, st.pts[i - 1][1] + (st.pts[i][1] - st.pts[i - 1][1]) * f];
  }
  const ctm = st.el.getScreenCTM();
  if (!ctm) return;
  const p = new DOMPoint(point[0], point[1]).matrixTransform(ctm);
  const stage = $('#stage').getBoundingClientRect();
  head.hidden = false;
  head.style.transform = `translate(${p.x - stage.left}px, ${p.y - stage.top}px)`;
}

function playPlot() {
  const plot = state.plot;
  if (!plot.timeline.length) return;
  if (plot.t >= plot.total) setPlotTime(0);
  plot.playing = true;
  plot.last = performance.now();
  $('#playBtn').classList.add('playing');
  const step = (now) => {
    if (!plot.playing) return;
    const dt = (now - plot.last) / 1000;
    plot.last = now;
    setPlotTime(plot.t + dt * plot.speed);
    if (plot.t >= plot.total) { stopPlot(); return; }
    plot.raf = requestAnimationFrame(step);
  };
  plot.raf = requestAnimationFrame(step);
}

function stopPlot() {
  const plot = state.plot;
  plot.playing = false;
  cancelAnimationFrame(plot.raf);
  $('#playBtn').classList.remove('playing');
}

// --- pan & zoom -------------------------------------------------------------------------

function layoutArtboard() {
  if (!state.doc || (!state.svg && !state.text?.svg)) return;
  const [w, h] = state.doc.size_px;
  for (const svg of [state.svg, state.text?.svg]) {
    if (!svg) continue;
    svg.style.width = `${w * state.zoom}px`;
    svg.style.height = `${h * state.zoom}px`;
  }
  const move = `translate(${state.panX}px, ${state.panY}px)`;
  $('#artboard').style.transform = move;
  $('#textArtboard').style.transform = move;
  if (state.studio === 'text') drawTextStage(true);
  $('#zoomLabel').textContent = `${Math.round(state.zoom * 100)}%`;
  updateGrid();
  positionPenHead();
}

function updateGrid() {
  const stage = $('#stage');
  const major = 50 * PX_PER_MM * state.zoom;
  const minor = 10 * PX_PER_MM * state.zoom;
  const layers = [];
  const sizes = [];
  const line = (color, vertical) => `linear-gradient(${vertical ? '90deg' : '0deg'}, ${color} 1px, transparent 1px)`;
  layers.push(line('var(--mat-line-major)', true), line('var(--mat-line-major)', false));
  sizes.push(`${major}px ${major}px`, `${major}px ${major}px`);
  if (minor >= 9) {
    layers.push(line('var(--mat-line)', true), line('var(--mat-line)', false));
    sizes.push(`${minor}px ${minor}px`, `${minor}px ${minor}px`);
  }
  stage.style.backgroundImage = layers.join(',');
  stage.style.backgroundSize = sizes.join(',');
  const pos = `${state.panX}px ${state.panY}px`;
  stage.style.backgroundPosition = layers.map(() => pos).join(',');
}

function fit() {
  if (!state.doc) return;
  const rect = $('#stage').getBoundingClientRect();
  const [w, h] = state.doc.size_px;
  const padX = 48, padTop = 40, padBottom = 76;
  const zoom = clamp(Math.min((rect.width - padX * 2) / w, (rect.height - padTop - padBottom) / h), 0.02, 64);
  state.zoom = zoom;
  state.panX = (rect.width - w * zoom) / 2;
  state.panY = padTop + (rect.height - padTop - padBottom - h * zoom) / 2;
  state.userMoved = false;
  layoutArtboard();
  drawOverlay();
}

function zoomAt(factor, cx, cy) {
  const zoom = clamp(state.zoom * factor, 0.02, 64);
  const wx = (cx - state.panX) / state.zoom;
  const wy = (cy - state.panY) / state.zoom;
  state.zoom = zoom;
  state.panX = cx - wx * zoom;
  state.panY = cy - wy * zoom;
  state.userMoved = true;
  layoutArtboard();
  drawOverlay();
}

function zoomCenter(factor) {
  const rect = $('#stage').getBoundingClientRect();
  zoomAt(factor, rect.width / 2, rect.height / 2);
}

function zoomTo(zoom) {
  zoomCenter(zoom / state.zoom);
}

// --- selection overlay & hit testing ----------------------------------------------------

// Layer boxes come in the source file's viewBox units. A flattened
// (hidden-line) render is written by vpype with a px viewBox instead, so
// map through whichever viewBox the preview actually has.
function previewBox(bbox) {
  const src = state.doc.viewbox;
  const vb = state.svg.viewBox.baseVal;
  if (!vb || !vb.width) return bbox;
  const sx = vb.width / src[2];
  const sy = vb.height / src[3];
  return [vb.x + (bbox[0] - src[0]) * sx, vb.y + (bbox[1] - src[1]) * sy, bbox[2] * sx, bbox[3] * sy];
}

function previewScale() {
  const vb = state.svg.viewBox.baseVal;
  return state.zoom * (state.doc.size_px[0] / (vb && vb.width ? vb.width : state.doc.viewbox[2]));
}

function drawOverlay() {
  if (!state.svg) return;
  state.svg.querySelector('.fh-overlay')?.remove();
  const doc = state.doc;
  const scale = previewScale();
  const pad = 6 / scale;
  const group = svgEl('g', { class: 'fh-overlay' });
  const add = (id, cls) => {
    const layer = doc.layers.find((l) => l.id === id);
    if (!layer?.bbox) return;
    const [x, y, w, h] = previewBox(layer.bbox);
    group.append(svgEl('rect', { class: cls, x: x - pad, y: y - pad, width: w + 2 * pad, height: h + 2 * pad, rx: 2 / scale }));
  };
  if (state.hover && state.hover !== state.selected) add(state.hover, 'fh-hover');
  if (state.selected) add(state.selected, 'fh-select');
  state.svg.append(group);
}

function layerAt(clientX, clientY) {
  if (!state.svg || !state.doc) return null;
  const ctm = state.svg.getScreenCTM();
  if (!ctm) return null;
  const p = new DOMPoint(clientX, clientY).matrixTransform(ctm.inverse());
  const doc = state.doc;
  const slack = 4 / previewScale();
  let best = null;
  for (const layer of doc.layers) {
    if (!layer.bbox) continue;
    const [x, y, w, h] = previewBox(layer.bbox);
    if (p.x >= x - slack && p.x <= x + w + slack && p.y >= y - slack && p.y <= y + h + slack) {
      const area = w * h;
      if (!best || area < best.area) best = { id: layer.id, area };
    }
  }
  return best ? best.id : null;
}

function bindStage() {
  const stage = $('#stage');
  let drag = null;

  stage.addEventListener('wheel', (e) => {
    if (!state.svg && !state.text.svg) return;
    e.preventDefault();
    const rect = stage.getBoundingClientRect();
    if (e.ctrlKey || e.metaKey) {
      zoomAt(Math.exp(-e.deltaY * (e.deltaMode === 1 ? 0.05 : 0.0022) * (e.ctrlKey && !e.metaKey ? 2.2 : 1)), e.clientX - rect.left, e.clientY - rect.top);
    } else {
      const k = e.deltaMode === 1 ? 16 : 1;
      state.panX -= (e.shiftKey && !e.deltaX ? e.deltaY : e.deltaX) * k;
      state.panY -= (e.shiftKey && !e.deltaX ? 0 : e.deltaY) * k;
      state.userMoved = true;
      layoutArtboard();
    }
  }, { passive: false });

  stage.addEventListener('pointerdown', (e) => {
    const text = state.studio === 'text';
    if (!(text ? state.text.svg : state.svg) || e.target.closest('.stage-toolbar, .player, .empty')) return;
    if (e.button !== 0 && e.button !== 1) return;
    if (text && textPointerDown(e)) return;
    drag = { x: e.clientX, y: e.clientY, panX: state.panX, panY: state.panY, moved: false, id: e.pointerId };
    stage.setPointerCapture(e.pointerId);
  });

  stage.addEventListener('pointermove', (e) => {
    if (state.studio === 'text' && state.text.drag) { textPointerMove(e); return; }
    if (drag && drag.id === e.pointerId) {
      const dx = e.clientX - drag.x;
      const dy = e.clientY - drag.y;
      if (!drag.moved && Math.hypot(dx, dy) > 3) {
        drag.moved = true;
        stage.classList.add('panning');
      }
      if (drag.moved) {
        state.panX = drag.panX + dx;
        state.panY = drag.panY + dy;
        state.userMoved = true;
        layoutArtboard();
      }
      return;
    }
    if (e.target.closest('.stage-toolbar, .player')) return;
    if (state.studio === 'text') { textPointerMove(e); return; }
    const id = layerAt(e.clientX, e.clientY);
    stage.classList.toggle('can-select', id !== null);
    if (id !== state.hover) {
      state.hover = id;
      drawOverlay();
      highlightRow();
    }
  });

  const end = (e) => {
    if (state.studio === 'text' && textPointerUp(e)) return;
    if (!drag || drag.id !== e.pointerId) return;
    stage.classList.remove('panning');
    if (!drag.moved && e.type === 'pointerup') {
      if (state.studio === 'text') selectText(null);
      else select(layerAt(e.clientX, e.clientY) ?? 0);
    }
    drag = null;
  };
  stage.addEventListener('pointerup', end);
  stage.addEventListener('pointercancel', end);
  stage.addEventListener('pointerleave', () => {
    if (state.text.hover !== null && !state.text.drag) {
      state.text.hover = null;
      drawTextStage(true);
    }
    if (state.hover !== null && !drag) {
      state.hover = null;
      drawOverlay();
      highlightRow();
    }
  });

  new ResizeObserver(() => {
    if (!state.svg && !state.text.svg) return;
    if (!state.userMoved) fit(); else layoutArtboard();
  }).observe(stage);
}

// --- left panel: layers & fonts --------------------------------------------------------

function renderLayers() {
  const list = $('#layerList');
  const doc = state.doc;
  $('#layersEmpty').hidden = Boolean(doc);
  if (!doc) {
    list.replaceChildren();
    return;
  }
  const hatchedCount = doc.layers.filter((l) => isHatched(l.id)).length;
  $('#layersAside').textContent = doc.layers.length ? plural(doc.layers.length, 'layer') : '';
  const rows = [];
  rows.push(h('li', {}, h('button', {
    type: 'button', class: 'layer-row', 'aria-current': String(state.selected === 0), 'data-layer': '0',
    onclick: () => select(0),
  },
  h('span', { class: 'layer-name' }, 'All layers'),
  h('span', { class: 'layer-side' }),
  h('span', { class: 'layer-meta' }, hatchedCount
    ? `Shared settings. ${plural(hatchedCount, 'layer')} hatched.`
    : 'Shared settings. No layer hatched yet: select one to start.'))));

  for (const layer of doc.layers) {
    const counts = [];
    if (layer.glyphs) counts.push(plural(layer.glyphs, 'glyph'));
    if (layer.shapes) counts.push(plural(layer.shapes, 'shape'));
    const strokes = state.layerStrokes[layer.id];
    if (strokes !== undefined) counts.push(plural(strokes, 'stroke'));
    const hidden = state.hiddenLayers.has(layer.id);
    // A sibling of the row's button, not inside it: nested controls are
    // announced and focused unpredictably.
    const eye = h('button', {
      type: 'button', class: 'eye-btn', 'aria-pressed': String(!hidden),
      title: hidden ? 'Show this layer’s strokes in the preview' : 'Hide this layer’s strokes in the preview',
      'aria-label': hidden ? `Show ${layer.label}` : `Hide ${layer.label}`,
      onclick: () => toggleLayerVisibility(layer.id),
    }, icon(hidden ? EYE_OFF : EYE));
    rows.push(h('li', { class: 'layer-item' }, eye, h('button', {
      type: 'button', class: 'layer-row has-eye', 'aria-current': String(state.selected === layer.id), 'data-layer': String(layer.id),
      onclick: () => select(layer.id),
      onmouseenter: () => { state.hover = layer.id; drawOverlay(); },
      onmouseleave: () => { state.hover = null; drawOverlay(); },
    },
    h('span', { class: 'layer-name', title: layer.label }, layerDot(layer.id), layer.label),
    h('span', { class: 'layer-side' }, isHatched(layer.id) ? h('span', { class: 'badge', title: 'Replaced by pen strokes in the export' }, 'Hatched') : null),
    layer.text ? h('span', { class: 'layer-text' }, layer.text) : null,
    h('span', { class: 'layer-meta' }, isHatched(layer.id) ? counts.join(', ') : [...counts, 'exported as is'].join(', ')))));
  }
  list.replaceChildren(...rows);
}

function highlightRow() {
  for (const row of document.querySelectorAll('.layer-row')) {
    row.style.background = Number(row.dataset.layer) === state.hover && state.hover ? 'var(--accent-soft)' : '';
  }
}

function layerDot(id) {
  const color = isHatched(id) ? assignedColor(id, 'hatched') : null;
  return color ? h('span', { class: 'layer-dot', style: `background:${color}`, title: `Pen colour ${color.toUpperCase()}` }) : null;
}

function toggleLayerVisibility(id) {
  const hidden = new Set(state.hiddenLayers);
  if (hidden.has(id)) hidden.delete(id); else hidden.add(id);
  state.hiddenLayers = hidden;
  renderLayers();
  applyView();
  updateDocTitle();
}

function renderFonts() {
  const fonts = state.doc?.fonts || [];
  $('#fontsSection').hidden = !fonts.length;
  const problems = fonts.filter((f) => f.status === 'missing').length;
  $('#fontsAside').textContent = problems ? `${problems} missing` : '';
  $('#fontList').replaceChildren(...fonts.map((f) => {
    let note;
    if (f.status === 'ok') note = `Installed (${f.file})`;
    else if (f.status === 'substituted') note = `${f.requested} isn’t installed. Using ${f.file} from the fallback list.`;
    else note = `Not installed. Drawn with ${f.file} instead, so letter shapes and spacing won’t match your design.`;
    const style = [f.weight !== 'normal' ? f.weight : '', f.style !== 'normal' ? f.style : ''].filter(Boolean).join(' ');
    return h('li', { class: 'font-status', 'data-status': f.status },
      h('span', { class: 'font-family' }, f.requested, style ? h('span', { class: 'section-aside' }, ` ${style}`) : null),
      h('span', { class: 'font-note' }, note),
      f.status !== 'ok' ? h('button', { type: 'button', class: 'btn small', onclick: () => $('#fontInput').click() }, 'Add font file…') : null);
  }));
}

// --- inspector ------------------------------------------------------------------------------

const syncers = [];

const isHatch = (p) => p.mode === 'hatch';
const isSingle = (p) => p.mode === 'singleline';
const fillOn = (p) => isHatch(p) && p.draw_hatch;
const coverageSpacing = (p) => fillOn(p) && (COVERAGE_FILLS.includes(p.fill_type) || (p.fill_type === 'concentric' && p.spacing <= p.pen_width));
const autoFillSpacing = (p) => (p.guarantee_coverage ? p.pen_width : p.pen_width * 2);

// "Reset" beside a setting the selected layer has its own value for.
function ownMark(keys) {
  const list = [].concat(keys);
  const button = h('button', {
    type: 'button', class: 'own-mark', title: 'This layer has its own value here. Click to use the shared setting again.',
    onclick: (e) => { e.preventDefault(); e.stopPropagation(); useSharedFor(list); },
  }, 'Reset');
  syncers.push(() => {
    const own = state.selected ? state.layers[state.selected] : null;
    const on = Boolean(own && list.some((k) => k in own));
    button.hidden = !on;
    button.parentElement?.classList.toggle('is-own', on);
  });
  return button;
}

function field(label, hint, ...body) {
  return h('div', { class: 'field' },
    label ? h('div', { class: 'field-top' }, h('span', { class: 'field-label' }, label)) : null,
    ...body,
    hint ? h('p', { class: 'field-hint' }, hint) : null);
}

function numberField({ key, label, hint, unit = 'mm', min, max, sliderMin = min, sliderMax = max, step, digits = 2, show, value, onSet }) {
  const read = value || ((p) => p[key]);
  const write = onSet || ((v, coalesce) => setParam(key, v, { coalesce }));
  const range = h('input', { type: 'range', min: String(sliderMin), max: String(sliderMax), step: String(step), 'aria-label': label });
  const input = h('input', { type: 'text', inputmode: 'decimal', class: 'num', 'aria-label': `${label} (${unit})` });
  range.addEventListener('input', () => write(Number(range.value), true));
  const commit = () => {
    const v = parseNumber(input.value);
    if (v === null) { sync(); return; }
    write(clamp(v, min, max), false);
    sync();
  };
  input.addEventListener('change', commit);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); commit(); input.select(); }
    if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
      e.preventDefault();
      const base = parseNumber(input.value) ?? read(current());
      const next = clamp(base + (e.key === 'ArrowUp' ? 1 : -1) * step * (e.shiftKey ? 10 : 1), min, max);
      input.value = fmt(next, digits);
      write(Number(next.toFixed(digits)), true);
    }
  });
  const row = field(label, hint, h('div', { class: 'field-row' }, range, h('div', { class: 'num-wrap' }, input, h('span', { class: 'num-unit' }, unit))));
  if (key) row.querySelector('.field-label').append(ownMark(key));
  function sync() {
    const p = current();
    row.hidden = show ? !show(p) : false;
    const v = read(p);
    range.value = String(v);
    if (document.activeElement !== input) input.value = fmt(v, digits);
  }
  syncers.push(sync);
  return row;
}

let switchCount = 0;

function switchField({ key, label, hint, show, read, write }) {
  // Tied to its label by id: a label otherwise activates the first control
  // inside it, which is the field's "Reset" button, not this switch.
  const input = h('input', { type: 'checkbox', role: 'switch', id: `switch-${++switchCount}` });
  input.addEventListener('change', () => (write ? write(input.checked) : setParam(key, input.checked)));
  const row = h('label', { class: 'switch-row', for: input.id },
    h('span', { class: 'field-label' }, label, key ? ownMark(key) : null),
    h('span', { class: 'switch' }, input, h('span')),
    hint ? h('span', { class: 'field-hint' }, hint) : null);
  syncers.push(() => {
    const p = current();
    row.hidden = show ? !show(p) : false;
    input.checked = Boolean(read ? read(p) : p[key]);
  });
  return row;
}

function segField({ key, label, hint, options, show }) {
  const seg = h('div', { class: 'seg full', role: 'radiogroup', 'aria-label': label });
  for (const [value, text, title] of options) {
    seg.append(h('button', { type: 'button', role: 'radio', 'data-value': String(value), title, onclick: () => setParam(key, value) }, text));
  }
  const row = field(label, hint, seg);
  row.querySelector('.field-label')?.append(ownMark(key));
  syncers.push(() => {
    const p = current();
    row.hidden = show ? !show(p) : false;
    for (const b of seg.children) b.setAttribute('aria-checked', String(b.dataset.value === String(p[key])));
  });
  return row;
}

function sectionHead(title, toggle, keys) {
  return h('div', { class: 'sec-head' }, h('h3', {}, title, keys ? ownMark(keys) : null), toggle || null);
}

function miniSwitch(key, label) {
  const input = h('input', { type: 'checkbox', role: 'switch', 'aria-label': label });
  input.addEventListener('change', () => setParam(key, input.checked));
  syncers.push(() => { input.checked = Boolean(current()[key]); });
  return h('label', { class: 'switch', title: label }, input, h('span'));
}

function fillTile(fill) {
  const svg = svgEl('svg', { viewBox: fill.viewbox.join(' '), 'aria-hidden': 'true' });
  svg.append(
    svgEl('path', { d: fill.outline, fill: 'none', stroke: 'currentColor', 'stroke-width': fill.pen, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }),
    svgEl('path', { d: fill.fill, fill: 'none', stroke: 'currentColor', 'stroke-width': fill.pen, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }),
  );
  return svg;
}

function buildInspector() {
  syncers.length = 0;
  const meta = state.meta;
  const root = $('#inspector');

  const target = h('div', { class: 'insp-target' });
  const note = h('p', { class: 'insp-note' });
  const hatchBtn = h('button', { type: 'button', class: 'btn small primary', onclick: () => setHatched(true) }, 'Hatch this layer');
  const resetBtn = h('button', { type: 'button', class: 'btn small', onclick: resetToShared, title: 'Drop this layer’s own values and use the shared settings' }, 'Reset to shared');
  const stopBtn = h('button', { type: 'button', class: 'btn small ghost', onclick: () => setHatched(false), title: 'Export this layer exactly as it is in your file' }, 'Don’t hatch');
  const actions = h('div', { class: 'insp-actions' }, hatchBtn, resetBtn, stopBtn);
  syncers.push(() => {
    const layer = state.doc?.layers.find((l) => l.id === state.selected);
    const hatched = Boolean(layer) && isHatched(layer.id);
    const own = hatched ? Object.keys(state.layers[layer.id]).length : 0;
    target.replaceChildren(layer ? layer.label : 'All layers', ...(hatched ? [h('span', { class: 'badge' }, 'Hatched')] : []));
    if (!layer) {
      note.textContent = 'The starting point for every layer you hatch. Only hatched layers are replaced in the export; every other layer stays exactly as it is in your file.';
    } else if (!hatched) {
      note.textContent = 'Not hatched: exported exactly as it is in your file. Hatch it, or change any setting below, to replace its text and filled shapes with pen strokes.';
    } else {
      note.textContent = own
        ? `Replaced in the export. ${plural(own, 'setting')} of its own; everything else follows the shared settings.`
        : 'Replaced in the export, using the shared settings.';
    }
    actions.hidden = !layer;
    hatchBtn.hidden = hatched;
    resetBtn.hidden = !own;
    stopBtn.hidden = !hatched;
  });
  const head = h('div', { class: 'insp-head' }, target, note, actions);

  // Drawing method
  const method = h('section', { class: 'insp-section' },
    segField({
      key: 'mode', label: 'Draw letters as',
      options: [['hatch', 'Filled outlines', 'Keep each letter’s outline and fill it with strokes'], ['singleline', 'Single-line font', 'Replace each letter with a single-stroke font']],
    }),
    numberField({ key: 'pen_width', label: 'Pen width', hint: 'The width of the line your pen actually draws. Coverage and spacing are worked out from it.', min: 0.05, max: 10, sliderMin: 0.05, sliderMax: 2, step: 0.01 }),
    colorField({
      key: 'color', label: 'Pen colour',
      hint: 'The stroke colour this layer is exported with, so each pen gets its own colour in your plotter software. Automatic keeps the default colours.',
      fallback: previewInk,
    }),
    switchField({
      key: 'optimize_travel', label: 'Optimise pen travel',
      hint: 'Reorders strokes so the pen moves less between them, often a third less or more. What gets drawn doesn’t change.',
    }));

  // Fill
  const tiles = h('div', { class: 'tiles', role: 'radiogroup', 'aria-label': 'Fill pattern' });
  for (const fill of meta.fills) {
    tiles.append(h('button', { type: 'button', role: 'radio', class: 'tile', 'data-value': fill.id, title: FILL_TEXT[fill.id], onclick: () => setParam('fill_type', fill.id) }, fillTile(fill), fill.label));
  }
  const fillDesc = h('p', { class: 'fill-desc' });
  const fillBody = h('div', { class: 'sec-body' },
    tiles,
    fillDesc,
    numberField({
      key: 'spacing', label: 'Line spacing', hint: 'Distance between lines or rings. The gaps are intentional and are never filled in.',
      min: 0.05, max: 50, sliderMin: 0.1, sliderMax: 10, step: 0.05, show: (p) => fillOn(p) && PATTERN_FILLS.includes(p.fill_type),
    }),
    fillSpacingField(),
    switchField({
      key: 'guarantee_coverage', label: 'Fill every gap',
      hint: 'Adds short strokes wherever the pattern left paper showing. Turn off for a lighter, faster fill.',
      show: coverageSpacing,
    }),
    numberField({ key: 'angle', label: 'Angle', unit: '°', min: -360, max: 360, sliderMin: 0, sliderMax: 180, step: 1, digits: 1, show: (p) => fillOn(p) && ANGLE_FILLS.includes(p.fill_type) }),
    segField({ key: 'zigzag_passes', label: 'Passes', hint: 'Extra passes are spread evenly across 180°.', options: [[1, '1'], [2, '2'], [3, '3']], show: (p) => fillOn(p) && p.fill_type === 'zigzag' }));
  syncers.push(() => {
    const p = current();
    for (const t of tiles.children) t.setAttribute('aria-checked', String(t.dataset.value === p.fill_type));
    fillDesc.textContent = FILL_TEXT[p.fill_type] || '';
    fillBody.setAttribute('aria-disabled', String(!p.draw_hatch));
  });
  const fillSection = h('section', { class: 'insp-section' }, sectionHead('Fill', miniSwitch('draw_hatch', 'Fill letters'), ['fill_type', 'draw_hatch']), fillBody);

  // Outline
  const outlineBody = h('div', { class: 'sec-body' },
    segField({
      key: 'contour_mode', label: 'Pen position',
      options: [['outer', 'Inside the edge', 'The pen’s outer edge follows the outline, so no ink spills outside'], ['centerline', 'On the edge', 'The pen is centred on the outline; half the line lands outside']],
      show: (p) => p.fill_type !== 'glyph_fill' || !p.draw_hatch,
    }),
    h('p', { class: 'field-hint', 'data-when': 'glyph' }, 'Glyph fill always draws the outline inside the edge.'),
    switchField({ key: 'contour_separate_layer', label: 'Put outlines on their own layer', hint: 'Handy for plotting the outline with a different pen.' }),
    colorField({
      key: 'contour_color', label: 'Outline colour',
      hint: 'Automatic uses the pen colour.',
      show: (p) => p.contour_separate_layer,
      fallback: (p) => p.color || previewInk(),
    }));
  const glyphNote = outlineBody.querySelector('[data-when="glyph"]');
  syncers.push(() => {
    const p = current();
    outlineBody.setAttribute('aria-disabled', String(!p.draw_contour));
    glyphNote.hidden = !(p.fill_type === 'glyph_fill' && p.draw_hatch);
  });
  const outlineSection = h('section', { class: 'insp-section' }, sectionHead('Outline', miniSwitch('draw_contour', 'Draw outlines'), ['draw_contour']), outlineBody);

  // Single-line font
  const picker = h('div', { class: 'font-picker', role: 'radiogroup', 'aria-label': 'Single-line font' });
  for (const font of meta.fonts) {
    const sample = svgEl('svg', { viewBox: font.viewbox.join(' '), preserveAspectRatio: 'xMinYMid meet', 'aria-hidden': 'true' });
    sample.append(svgEl('path', { d: font.d, fill: 'none', stroke: 'currentColor', 'stroke-width': '1.1', 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }));
    picker.append(h('button', { type: 'button', role: 'radio', class: 'font-option', 'data-value': font.id, onclick: () => setParam('singleline_font', font.id) },
      sample,
      h('span', { class: 'font-id' }, font.accented ? `${font.id}, accents` : font.id)));
  }
  syncers.push(() => {
    const p = current();
    for (const b of picker.children) b.setAttribute('aria-checked', String(b.dataset.value === p.singleline_font));
  });
  const singleSection = h('section', { class: 'insp-section' },
    sectionHead('Single-line font', null, ['singleline_font']),
    h('div', { class: 'sec-body' },
      picker,
      switchField({ key: 'singleline_round_corners', label: 'Round the corners', hint: 'Smooths each stroke’s sharp turns.' }),
      h('p', { class: 'field-hint' }, 'Only text is replaced. Filled shapes stay as they are in the file.')));

  // Advanced
  const more = h('details', { class: 'more' },
    h('summary', {}, 'Stroke joining and inset'),
    h('div', { class: 'sec-body' },
      switchField({ key: 'merge_ends', label: 'Join strokes', hint: 'Links neighbouring strokes into one where the join stays inside the letter, so the pen lifts less.' }),
      numberField({ key: 'merge_tolerance', label: 'Join tolerance', hint: 'How far a join may stray outside the letter. Higher means fewer lifts but risks crossing thin gaps.', min: 0, max: 20, sliderMax: 3, step: 0.05, show: (p) => p.merge_ends }),
      numberField({ key: 'inset', label: 'Inset', hint: 'Shrinks the fill area away from the outline.', min: 0, max: 50, sliderMax: 3, step: 0.05 })));
  const moreSection = h('section', { class: 'insp-section' }, more);

  syncers.push(() => {
    const p = current();
    fillSection.hidden = !isHatch(p);
    outlineSection.hidden = !isHatch(p);
    moreSection.hidden = !isHatch(p);
    singleSection.hidden = !isSingle(p);
  });

  // Whole document
  const available = meta.occult_available;
  const occultSwitch = (key, label, hint) => {
    const input = h('input', { type: 'checkbox', role: 'switch', disabled: !available });
    input.addEventListener('change', () => setOccult(key, input.checked));
    syncers.push(() => { input.checked = Boolean(state.occult[key]); });
    return h('label', { class: 'switch-row' }, h('span', { class: 'field-label' }, label), h('span', { class: 'switch' }, input, h('span')), hint ? h('span', { class: 'field-hint' }, hint) : null);
  };
  const occultOptions = h('div', { class: 'sec-body' },
    occultSwitch('ignore_layers', 'Within layers too', 'Shapes also hide what they overlap on their own layer.'),
    occultSwitch('keep_occulted', 'Keep the removed lines', 'Moves them to their own “occulted” layer instead of deleting them.'),
    h('p', { class: 'note warn' }, 'The export becomes a flattened, lines-only SVG: fills, gradients and grouping in the rest of the file are not kept, and every layer with text is hatched, since text can’t survive in a lines-only file. Letter counters are treated as solid.'));
  syncers.push(() => { occultOptions.hidden = !state.occult.enabled; });
  const docSection = h('section', { class: 'insp-section doc-wide' },
    sectionHead('Whole document'),
    h('div', { class: 'sec-body' },
      occultSwitch('enabled', 'Hide lines behind text', available
        ? 'Treats every letter as opaque and cuts whatever artwork is drawn behind it.'
        : 'Needs the occult plugin. Install it with: pip install vpype-occult'),
      occultOptions));

  const foot = h('div', { class: 'insp-foot' },
    h('button', { type: 'button', class: 'btn small', onclick: saveSettings, title: 'Download these settings as a file' }, 'Save settings…'),
    h('button', { type: 'button', class: 'btn small', onclick: () => $('#presetInput').click(), title: 'Load settings from a file' }, 'Load settings…'),
    h('button', { type: 'button', class: 'btn small ghost', onclick: resetAll }, 'Reset all'));

  root.replaceChildren(head, method, fillSection, outlineSection, singleSection, moreSection, docSection, foot);
}

function fillSpacingField() {
  const auto = h('input', { type: 'checkbox' });
  const row = numberField({
    key: 'fill_spacing', label: 'Line spacing',
    hint: 'Distance between strokes. Automatic uses one pen width, or two when “Fill every gap” is off.',
    min: 0.05, max: 50, sliderMin: 0.05, sliderMax: 5, step: 0.01,
    show: coverageSpacing,
    value: (p) => (p.fill_spacing ?? autoFillSpacing(p)),
  });
  const range = row.querySelector('input[type="range"]');
  const input = row.querySelector('.num');
  auto.addEventListener('change', () => {
    const p = current();
    setParam('fill_spacing', auto.checked ? null : Number(autoFillSpacing(p).toFixed(2)));
  });
  row.querySelector('.field-top').append(h('label', { class: 'inline-check' }, auto, 'Automatic'));
  syncers.push(() => {
    const isAuto = current().fill_spacing === null || current().fill_spacing === undefined;
    auto.checked = isAuto;
    range.disabled = isAuto;
    input.disabled = isAuto;
  });
  return row;
}

// Pen colour: a colour well plus "Automatic" (null = the export's own
// per-layer colour, and the preview's Ink colour).
function colorField({ key, label, hint, show, fallback }) {
  const auto = h('input', { type: 'checkbox' });
  const well = h('input', { type: 'color', class: 'color-well', 'aria-label': label });
  const code = h('span', { class: 'color-code' });
  well.addEventListener('input', () => setParam(key, well.value, { coalesce: true }));
  auto.addEventListener('change', () => setParam(key, auto.checked ? null : fallback(current())));
  const row = field(label, hint, h('div', { class: 'field-row color-row' }, well, code));
  row.querySelector('.field-label').append(ownMark(key));
  row.querySelector('.field-top').append(h('label', { class: 'inline-check' }, auto, 'Automatic'));
  syncers.push(() => {
    const p = current();
    row.hidden = show ? !show(p) : false;
    const value = p[key] || null;
    auto.checked = value === null;
    well.value = value || fallback(p);
    code.textContent = value ? value.toUpperCase() : 'Automatic';
  });
  return row;
}

const HEX_COLOR = /^#[0-9a-f]{6}$/i;
const previewInk = () => (HEX_COLOR.test(state.view.ink) ? state.view.ink : '#16181a');
// The colour a generated group is exported with, or null for automatic.
function assignedColor(layerId, kind) {
  const p = layerParams(layerId);
  return (kind === 'contour' ? p.contour_color || p.color : p.color) || null;
}

function syncInspector() {
  if (!state.meta) return;
  for (const sync of syncers) sync();
}

// --- presets ---------------------------------------------------------------------------------

function saveSettings() {
  const data = { fonthatch_settings: 1, units: 'mm', defaults: state.defaults, layers: state.layers, occult: state.occult };
  download('fonthatch-settings.json', JSON.stringify(data, null, 2), 'application/json')
    .catch((err) => toast(err.message || String(err), 'error'));
}

async function loadSettings(file) {
  try {
    const data = JSON.parse(await file.text());
    if (!data || typeof data !== 'object' || !data.defaults) throw new Error('bad');
    record();
    const allowed = Object.keys(state.meta.defaults);
    const pick = (obj) => Object.fromEntries(Object.entries(obj || {}).filter(([k]) => allowed.includes(k)));
    state.defaults = { ...state.meta.defaults, ...pick(data.defaults) };
    // Older files stored every setting per layer; keep just the differences.
    // Every layer listed is hatched, even one left with no differences.
    state.layers = Object.fromEntries(Object.entries(data.layers || {}).map(([k, v]) => [k, ownSettings(pick(v))]));
    state.occult = { ...OCCULT_DEFAULTS, ...(data.occult || {}) };
    settingsChanged();
    toast(`Loaded settings from ${file.name}.`);
  } catch {
    toast(`${file.name} isn’t a FontHatch settings file.`, 'error');
  }
}

function resetAll() {
  record();
  state.defaults = clone(state.meta.defaults);
  state.layers = {};
  state.occult = { ...OCCULT_DEFAULTS };
  settingsChanged();
}

// --- projects ----------------------------------------------------------------------------------

// A project (.fonthatch) is these settings plus a link to the SVG, which
// stays where it is. Only the server can learn where files live (through
// native dialogs), so it keeps the link; this side decides what's saved.

const PROJECT_EXT = /\.fonthatch$/i;
const basename = (path) => String(path || '').split(/[\\/]/).pop();

function projectSettings() {
  return {
    units: 'mm',
    defaults: state.defaults,
    layers: payload().layers,
    occult: state.occult,
    // Layer numbers can shift when the SVG is edited; the names let each
    // layer's settings find it again.
    layer_labels: Object.fromEntries((state.doc?.layers || []).map((l) => [l.id, l.label])),
    hidden_layers: [...state.hiddenLayers].sort((a, b) => a - b),
    ink: state.view.ink,
    machine: state.machine,
    // The server saves the document's own edits; this makes them count
    // towards "Edited".
    text_edits: state.textEdits,
  };
}

function projectKey() {
  return JSON.stringify([state.doc?.source_path, projectSettings()]);
}

function projectEdited() {
  return Boolean(state.project && state.project.saved !== projectKey());
}

function updateDocTitle() {
  const doc = state.doc;
  if (!doc) return;
  const project = state.project;
  const name = project ? project.name.replace(PROJECT_EXT, '') : doc.name;
  $('#docName').textContent = name;
  $('#docName').title = project?.path || doc.source_path || doc.name;
  const link = $('#docLink');
  link.hidden = !project;
  link.disabled = !state.meta?.dialogs;
  link.title = `Linked to ${doc.source_path || doc.name}\nClick to link the project to another SVG.`;
  $('#docLinkName').textContent = doc.name;
  const edited = projectEdited();
  $('#docEdited').hidden = !edited;
  document.title = `${edited ? '• ' : ''}${name} · FontHatch`;
  $('#saveProjectBtn').disabled = false;
}

// The layer of `doc` that saved settings for layer `id` (then named
// `label`) belong to: the same number while the name still matches, else
// the one layer with that name, else the same number.
function matchLayer(id, label, doc) {
  const same = doc.layers.find((l) => String(l.id) === String(id));
  if (!label || same?.label === label) return same ? same.id : null;
  const named = doc.layers.filter((l) => l.label === label);
  if (named.length === 1) return named[0].id;
  return same ? same.id : null;
}

// Puts a project's saved settings in place for `doc`. Returns how many
// layers' own settings found no layer to go to.
function applyProjectSettings(saved, doc) {
  const allowed = Object.keys(state.meta.defaults);
  const pick = (obj) => Object.fromEntries(Object.entries(obj || {}).filter(([k]) => allowed.includes(k)));
  const labels = saved.layer_labels || {};
  state.defaults = { ...state.meta.defaults, ...pick(saved.defaults) };
  const layers = {};
  let lost = 0;
  for (const [id, settings] of Object.entries(saved.layers || {})) {
    const target = matchLayer(id, labels[id], doc);
    if (target === null) { lost += 1; continue; }
    const own = ownSettings(pick(settings));
    if (Object.keys(own).length) layers[target] = own;
  }
  state.layers = layers;
  state.hiddenLayers = new Set((saved.hidden_layers || []).map((id) => matchLayer(id, labels[id], doc)).filter((id) => id !== null));
  state.occult = { ...OCCULT_DEFAULTS, ...(saved.occult || {}) };
  state.textEdits = Array.isArray(saved.text_edits) ? saved.text_edits : [];
  for (const key of Object.keys(MACHINE_DEFAULTS)) {
    if (Number.isFinite(saved.machine?.[key])) state.machine = { ...state.machine, [key]: saved.machine[key] };
  }
  if ([...$('#inkSelect').options].some((o) => o.value === saved.ink)) state.view = { ...state.view, ink: saved.ink };
  return lost;
}

// Shows `doc` as project `res` (the server's answer to opening it).
// `saved`: what counts as unchanged; by default, the settings as loaded.
function showProject(res, doc, name, { saved } = {}) {
  let lost = 0;
  adoptDocument(doc, (desc) => {
    lost = applyProjectSettings(res.project, desc);
    state.project = { path: res.path, name: basename(res.path) || name, saved: saved === undefined ? projectKey() : saved };
  });
  if (lost) toast(`Settings for ${plural(lost, 'layer')} matched no layer in ${doc.name}, so they were left out.`);
}

function openedProject(res, name) {
  if (!res.document) { askToLocate(res, name); return; }
  showProject(res, res.document, name);
  if (res.changed) toast(`${res.document.name} has changed since this project was saved.`);
}

// Open… in a window with native dialogs: an SVG or a project, by path.
async function openAny() {
  if (!state.meta?.dialogs) { $('#fileInput').click(); return; }
  try {
    const res = await api('/api/open', { method: 'POST' });
    if (res.cancelled) return;
    if (res.project) openedProject(res, basename(res.path)); else adoptDocument(res.document);
  } catch (err) {
    toast(err.message, 'error');
  }
}

// A project dropped on the page: its SVG can only be found at the
// absolute path it records, since the project's own location is unknown.
async function openProjectFile(file) {
  setBusy(true, 'Opening the project…');
  try {
    const res = await api('/api/projects', { method: 'POST', body: await file.arrayBuffer() });
    setBusy(false);
    openedProject(res, file.name);
  } catch (err) {
    toast(err.message, 'error');
    setBusy(false);
  }
}

// An Open dialog for an SVG, starting in the folder of `near`. Resolves to
// the opened document, or null.
async function pickSvg(near) {
  try {
    const res = await api(`/api/open?kind=svg${near ? `&near=${encodeURIComponent(near)}` : ''}`, { method: 'POST' });
    return res.cancelled ? null : res.document;
  } catch (err) {
    toast(err.message, 'error');
    return null;
  }
}

let pendingProject = null;

function askToLocate(res, name) {
  pendingProject = { res, name };
  const missing = res.missing;
  const dialogs = Boolean(state.meta?.dialogs);
  $('#relinkTitle').textContent = `Can’t find ${missing.name || 'the SVG'}`;
  $('#relinkText').textContent = (missing.error
    ? `${missing.error} `
    : `${basename(res.path) || name} links to an SVG that has been moved, renamed or deleted. `)
    + (dialogs
      ? 'Locate it to open the project, then save the project to keep the new link.'
      : 'Open the project in the FontHatch app to locate it.');
  $('#relinkPath').textContent = missing.path ? `Last seen at ${missing.path}` : '';
  $('#relinkLocate').hidden = !dialogs;
  $('#relinkDialog').hidden = false;
  (dialogs ? $('#relinkLocate') : $('#relinkCancel')).focus();
}

function closeRelink() {
  pendingProject = null;
  $('#relinkDialog').hidden = true;
}

async function locateMissing() {
  const pending = pendingProject;
  if (!pending) return;
  const doc = await pickSvg(pending.res.path || pending.res.missing.path);
  if (!doc || pendingProject !== pending) return;
  closeRelink();
  showProject(pending.res, doc, pending.name, { saved: null });
  toast(`Linked to ${doc.name}. Save the project to keep the new link.`);
}

// Points the open project at another SVG, keeping the current settings.
async function relinkProject() {
  if (!state.project || !state.doc) return;
  const doc = await pickSvg(state.doc.source_path || state.project.path);
  if (!doc) return;
  const previous = state.project;
  showProject({ project: projectSettings(), path: previous.path }, doc, previous.name, { saved: previous.saved });
  if (projectEdited()) toast(`Linked to ${doc.name}. Save the project to keep the new link.`);
}

async function saveProject({ as = false } = {}) {
  if (!state.doc || !state.meta?.dialogs) return;
  const button = $('#saveProjectBtn');
  button.disabled = true;
  try {
    // A dropped or uploaded SVG has no place on disk yet: the server saves a
    // copy beside the project and links that (res.copied_svg).
    const path = as ? null : state.project?.path || null;
    const res = await api(`/api/documents/${state.doc.id}/project`, { method: 'POST', json: { project: projectSettings(), path } });
    if (!res.path) return;
    if (res.document) state.doc = { ...state.doc, source_path: res.document.source_path };
    state.project = { path: res.path, name: basename(res.path), saved: projectKey() };
    toast(res.copied_svg
      ? `Saved ${basename(res.path)} with a copy of the SVG beside it (${basename(res.copied_svg)}).`
      : `Saved ${basename(res.path)}.`);
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    button.disabled = false;
    updateDocTitle();
  }
}

// --- machine popover ---------------------------------------------------------------------------

function openMachinePopover() {
  const pop = $('#machinePopover');
  if (!pop.hidden) { closeMachinePopover(); return; }
  $('#mDraw').value = fmt(state.machine.draw, 1);
  $('#mTravel').value = fmt(state.machine.travel, 1);
  $('#mLift').value = fmt(state.machine.lift, 2);
  $('#mAccel').value = fmt(state.machine.accel, 0);
  pop.hidden = false;
  const anchor = $('#statTime').getBoundingClientRect();
  pop.style.left = `${clamp(anchor.left, 8, window.innerWidth - pop.offsetWidth - 8)}px`;
  pop.style.top = `${anchor.top - pop.offsetHeight - 8}px`;
  $('#mDraw').focus();
}

function closeMachinePopover() {
  $('#machinePopover').hidden = true;
}

function readMachine() {
  const read = (id, lo, hi, fallback) => {
    const v = parseNumber($(id).value);
    return v === null ? fallback : clamp(v, lo, hi);
  };
  state.machine = {
    draw: read('#mDraw', 1, 1000, state.machine.draw),
    travel: read('#mTravel', 1, 2000, state.machine.travel),
    lift: read('#mLift', 0, 5, state.machine.lift),
    accel: read('#mAccel', 0, 100000, state.machine.accel),
  };
  savePrefs();
  computeStats();
  if (state.view.mode === 'plot') enterPlot();
}

// --- toasts ----------------------------------------------------------------------------------------

// Info toasts fade on their own; an error stays until it's dismissed, since
// it usually needs reading more than once.
function toast(message, kind = 'info') {
  const error = kind === 'error';
  const el = h('div', { class: `toast ${error ? 'error' : ''}`, role: error ? 'alert' : 'status' },
    h('span', {}, message),
    error ? h('button', { type: 'button', class: 'toast-close', 'aria-label': 'Dismiss', title: 'Dismiss', onclick: () => el.remove() }, '×') : null);
  const box = $('#toasts');
  box.append(el);
  while (box.children.length > 4) box.firstElementChild.remove();
  if (!error) setTimeout(() => el.remove(), 3800);
}

// --- theme -------------------------------------------------------------------------------------------

function applyTheme() {
  const dark = state.theme ? state.theme === 'dark' : window.matchMedia('(prefers-color-scheme: dark)').matches;
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
}

function toggleTheme() {
  state.theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
  savePrefs();
  applyTheme();
}

// --- chrome bindings -----------------------------------------------------------------------------------

function isTyping(e) {
  const t = e.target;
  return t instanceof HTMLElement && (t.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(t.tagName)) && t.type !== 'checkbox' && t.type !== 'range';
}

function bindChrome() {
  $('#openBtn').addEventListener('click', openAny);
  $('#newBtn').addEventListener('click', newProject);
  $('#emptyOpenBtn').addEventListener('click', openAny);
  $('#saveProjectBtn').addEventListener('click', () => saveProject());
  $('#docLink').addEventListener('click', relinkProject);
  $('#relinkCancel').addEventListener('click', closeRelink);
  $('#relinkLocate').addEventListener('click', locateMissing);
  $('#sampleBtn').addEventListener('click', loadSample);
  $('#exportBtn').addEventListener('click', exportSvg);
  $('#undoBtn').addEventListener('click', undo);
  $('#redoBtn').addEventListener('click', redo);
  $('#themeBtn').addEventListener('click', toggleTheme);
  $('#fileInput').addEventListener('change', (e) => { openFile(e.target.files[0]); e.target.value = ''; });
  $('#fontInput').addEventListener('change', (e) => { if (e.target.files[0]) uploadFont(e.target.files[0]); e.target.value = ''; });
  $('#presetInput').addEventListener('change', (e) => { if (e.target.files[0]) loadSettings(e.target.files[0]); e.target.value = ''; });

  for (const button of document.querySelectorAll('#viewSeg button')) {
    button.setAttribute('role', 'radio');
    button.addEventListener('click', () => setViewMode(button.dataset.view));
  }
  $('#sourceToggle').addEventListener('click', () => toggleView('source'));
  $('#dimToggle').addEventListener('click', () => toggleView('dim'));
  $('#travelToggle').addEventListener('click', () => toggleView('travel'));
  $('#inkSelect').addEventListener('change', (e) => { state.view = { ...state.view, ink: e.target.value }; savePrefs(); applyView(); });
  $('#zoomInBtn').addEventListener('click', () => zoomCenter(1.25));
  $('#zoomOutBtn').addEventListener('click', () => zoomCenter(0.8));
  $('#zoomLabel').addEventListener('click', () => zoomTo(1));
  $('#fitBtn').addEventListener('click', fit);

  $('#playBtn').addEventListener('click', () => (state.plot.playing ? stopPlot() : playPlot()));
  $('#scrubber').addEventListener('input', (e) => {
    stopPlot();
    setPlotTime((Number(e.target.value) / 1000) * state.plot.total);
  });
  $('#speedSelect').addEventListener('change', (e) => { state.plot.speed = Number(e.target.value); });

  $('#liveToggle').checked = state.live;
  $('#liveToggle').addEventListener('change', (e) => {
    state.live = e.target.checked;
    savePrefs();
    if (state.live && state.render.dirty) runRender();
    updateRenderState();
  });
  $('#renderNowBtn').addEventListener('click', runRender);

  $('#statTime').addEventListener('click', openMachinePopover);
  $('#mDone').addEventListener('click', () => { readMachine(); closeMachinePopover(); });
  $('#mReset').addEventListener('click', () => {
    $('#mDraw').value = MACHINE_DEFAULTS.draw;
    $('#mTravel').value = MACHINE_DEFAULTS.travel;
    $('#mLift').value = MACHINE_DEFAULTS.lift;
    $('#mAccel').value = MACHINE_DEFAULTS.accel;
    readMachine();
  });
  for (const id of ['#mDraw', '#mTravel', '#mLift', '#mAccel']) {
    $(id).addEventListener('change', readMachine);
    $(id).addEventListener('keydown', (e) => { if (e.key === 'Enter') { readMachine(); closeMachinePopover(); } });
  }
  document.addEventListener('pointerdown', (e) => {
    const pop = $('#machinePopover');
    if (!pop.hidden && !pop.contains(e.target) && !$('#statTime').contains(e.target)) closeMachinePopover();
  });

  // Drag and drop anywhere.
  let depth = 0;
  const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes('Files');
  window.addEventListener('dragenter', (e) => { if (!hasFiles(e)) return; e.preventDefault(); depth += 1; $('#dropVeil').hidden = false; });
  window.addEventListener('dragover', (e) => { if (hasFiles(e)) e.preventDefault(); });
  window.addEventListener('dragleave', () => { depth = Math.max(0, depth - 1); if (!depth) $('#dropVeil').hidden = true; });
  window.addEventListener('drop', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    depth = 0;
    $('#dropVeil').hidden = true;
    const file = e.dataTransfer.files[0];
    if (file) openFile(file);
  });

  window.addEventListener('keydown', (e) => {
    const mod = e.metaKey || e.ctrlKey;
    const key = e.key.toLowerCase();
    if (!$('#relinkDialog').hidden) { if (e.key === 'Escape') closeRelink(); return; }
    if (mod && key === 'o') { e.preventDefault(); openAny(); return; }
    if (mod && key === 'n') { e.preventDefault(); newProject(); return; }
    if (mod && (key === '1' || key === '2')) { e.preventDefault(); setStudio(key === '1' ? 'text' : 'plot'); return; }
    if (mod && key === 's') {
      e.preventDefault();
      if (state.meta?.dialogs) saveProject({ as: e.shiftKey }); else exportSvg();
      return;
    }
    if (mod && key === 'e') { e.preventDefault(); exportSvg(); return; }
    if (mod && key === 'enter') { e.preventDefault(); runRender(); return; }
    if (e.key === 'Escape') {
      closeMachinePopover();
      if (isTyping(e)) return;
      if (state.studio === 'text') textKeydown(e); else select(0);
      return;
    }
    if (isTyping(e)) return;
    if (state.studio === 'text' && textKeydown(e)) return;
    if (mod && key === 'z') { e.preventDefault(); if (e.shiftKey) redo(); else undo(); return; }
    if (mod && key === 'y') { e.preventDefault(); redo(); return; }
    if (mod || e.altKey || !state.svg) return;
    if (key === 'f') fit();
    else if (key === '0') zoomTo(1);
    else if (key === '+' || key === '=') zoomCenter(1.25);
    else if (key === '-' || key === '_') zoomCenter(0.8);
    else if (key === '1') setViewMode('ink');
    else if (key === '2') setViewMode('paths');
    else if (key === '3') setViewMode('plot');
    else if (key === 'o') toggleView('source');
    else if (key === ' ' && state.view.mode === 'plot') { e.preventDefault(); if (state.plot.playing) stopPlot(); else playPlot(); }
  });

  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => { if (!state.theme) applyTheme(); });
  window.addEventListener('beforeunload', () => {
    if (state.doc) navigator.sendBeacon?.(`/api/documents/${state.doc.id}/close`);
  });
}

function buildEmptyState() {
  const box = $('#emptySpecimens');
  box.replaceChildren(...state.meta.fills.map((fill) => h('figure', {}, fillTile(fill), h('figcaption', {}, fill.label))));
}

// --- boot ------------------------------------------------------------------------------------------------

async function boot() {
  loadPrefs();
  applyTheme();
  bindChrome();
  bindStage();
  applyView();
  updateRenderState();
  try {
    state.meta = await api('/api/meta');
  } catch (err) {
    toast(err.message, 'error');
    return;
  }
  const allowed = Object.keys(state.meta.defaults);
  const stored = Object.fromEntries(Object.entries(state.defaults || {}).filter(([k]) => allowed.includes(k)));
  state.defaults = { ...state.meta.defaults, ...stored };
  $('#saveProjectBtn').hidden = !state.meta.dialogs;
  buildEmptyState();
  buildInspector();
  syncInspector();
  renderLayers();
}

boot();
