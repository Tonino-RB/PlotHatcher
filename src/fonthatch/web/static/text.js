/* FontHatch — the Text studio.

   Fix typos, restyle letters and words, add and move text, set paragraph
   layout. Edits never touch the SVG on disk: the page keeps a list of edited
   and new blocks (state.textEdits, saved in the project), the server applies
   it to a working copy, and the Plot studio hatches that copy.

   The stage draws the server's real glyph outlines (the fonts the pen will
   use), not the browser's text rendering, over the document with its own
   <text> hidden. Shares the page's state, undo history, zoom and pan with
   app.js, which calls the hooks at the end of this file. */

const TEXT_PUSH_DELAY = 220;
const PT_PER_PX = 0.75;
const EDIT_KEYS = ['id', 'source', 'layer', 'x', 'y', 'align', 'line_height', 'width', 'paragraphs', 'deleted'];
const STYLE_KEYS = ['font_family', 'font_size', 'font_weight', 'font_style', 'letter_spacing', 'word_spacing', 'fill'];
const WEIGHTS = [
  ['100', 'Thin'], ['200', 'Extra light'], ['300', 'Light'], ['normal', 'Regular'], ['500', 'Medium'],
  ['600', 'Semibold'], ['bold', 'Bold'], ['800', 'Extra bold'], ['900', 'Black'],
];
const ALIGN_LABELS = [['start', 'Left', 'Align the lines on their left end (the text’s anchor)'], ['middle', 'Centre', 'Centre the lines on the anchor'], ['end', 'Right', 'Align the lines on their right end']];

state.studio = 'plot';
state.textEdits = [];
state.text = {
  model: null, svg: null, selected: null, hover: null, tool: 'select',
  seq: 0, timer: 0, dirty: false, pushing: false, plotStale: false,
  rebuildEditor: false, families: null, drag: null, lastStyle: null, lastRange: null,
};

// --- small helpers -----------------------------------------------------------------

const affApply = (m, x, y) => [m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5]];
function affInvert(m) {
  const det = m[0] * m[3] - m[1] * m[2];
  if (!det) return [1, 0, 0, 1, 0, 0];
  return [m[3] / det, -m[1] / det, -m[2] / det, m[0] / det, (m[2] * m[5] - m[3] * m[4]) / det, (m[1] * m[4] - m[0] * m[5]) / det];
}
const affScale = (m) => Math.sqrt(Math.abs(m[0] * m[3] - m[1] * m[2])) || 1;

const pxPerViewbox = () => (state.doc ? state.doc.size_px[0] / state.doc.viewbox[2] : 1);
// Document px per local unit of a block: font sizes and positions are in local units.
const pxPerLocal = (block) => affScale(block.view_matrix || [1, 0, 0, 1, 0, 0]) * pxPerViewbox();
const styleOf = (span) => Object.fromEntries(STYLE_KEYS.map((k) => [k, span[k] ?? null]));
const sameStyle = (a, b) => STYLE_KEYS.every((k) => (a[k] ?? null) === (b[k] ?? null));
const blockText = (block) => block.paragraphs.map((p) => p.map((s) => s.text).join('')).join('\n');
const isBold = (w) => w === 'bold' || w === 'bolder' || Number(w) >= 600;
const newBlockId = () => `n${Array.from(crypto.getRandomValues(new Uint8Array(6)), (b) => b.toString(16).padStart(2, '0')).join('')}`;

function editOf(block) {
  const edit = {};
  for (const key of EDIT_KEYS) edit[key] = clone(block[key] ?? (key === 'deleted' ? false : null));
  return edit;
}

function blockById(id) {
  return state.text.model?.blocks.find((b) => b.id === id) || null;
}

function selectedBlock() {
  const block = blockById(state.text.selected);
  return block && !block.deleted ? block : null;
}

function isEdited(id) {
  return state.textEdits.some((e) => e.id === id);
}

function mergeSpans(spans) {
  const out = [];
  for (const span of spans) {
    const last = out[out.length - 1];
    if (last && sameStyle(last, span)) last.text += span.text;
    else if (span.text || !out.length) out.push({ ...span });
  }
  if (out.length > 1 && !out[0].text) out.shift();
  return out;
}

const paragraphLength = (spans) => spans.reduce((n, s) => n + s.text.length, 0);

// --- edits: local model, server sync ----------------------------------------------------

// Changes one block: the local model at once (so the editor and the panels
// answer immediately), the edit list for undo and the project, and the
// server a moment later.
function updateBlock(id, change, { coalesce = null, fromEditor = false } = {}) {
  const model = state.text.model;
  const block = blockById(id);
  if (!model || !block) return;
  const next = { ...block, ...change };
  if (JSON.stringify(editOf(next)) === JSON.stringify(editOf(block))) return;
  record(coalesce ? `text:${id}:${coalesce}` : null);
  model.blocks = model.blocks.map((b) => (b.id === id ? next : b));
  setEdit(editOf(next));
  textChanged({ rebuildEditor: !fromEditor });
}

function setEdit(edit) {
  const i = state.textEdits.findIndex((e) => e.id === edit.id);
  state.textEdits = i < 0 ? [...state.textEdits, edit] : state.textEdits.map((e, k) => (k === i ? edit : e));
}

function textChanged({ rebuildEditor = true } = {}) {
  state.text.dirty = true;
  state.text.plotStale = true;
  drawTextStage();
  renderTextBlocks();
  syncTextInspector({ rebuildEditor });
  updateDocTitle();
  clearTimeout(state.text.timer);
  state.text.timer = setTimeout(pushTextEdits, TEXT_PUSH_DELAY);
}

async function pushTextEdits() {
  if (!state.doc) return;
  clearTimeout(state.text.timer);
  const seq = ++state.text.seq;
  const docId = state.doc.id;
  state.text.dirty = false;
  state.text.pushing = true;
  setTextStatus('Updating the text…', true);
  try {
    const res = await api(`/api/documents/${docId}/text`, { method: 'POST', json: { edits: state.textEdits } });
    if (seq !== state.text.seq || state.doc?.id !== docId) return;
    state.doc = res.document;
    adoptTextModel(res.model);
    renderLayers();
    renderFonts();
    setTextStatus('');
  } catch (err) {
    if (seq !== state.text.seq) return;
    setTextStatus('The text couldn’t be updated.', false, true);
    toast(err.message, 'error');
  } finally {
    if (seq === state.text.seq) state.text.pushing = false;
  }
}

// Takes the server's model. Edits made since the request left win over it
// (their glyphs arrive with the next answer).
function adoptTextModel(model) {
  if (state.text.dirty && state.text.model) {
    const local = new Map(state.text.model.blocks.map((b) => [b.id, b]));
    const edited = new Set(state.textEdits.map((e) => e.id));
    model.blocks = model.blocks.map((b) => (edited.has(b.id) && local.has(b.id) ? { ...b, ...editOf(local.get(b.id)) } : b));
    for (const b of state.text.model.blocks) if (!model.blocks.some((x) => x.id === b.id)) model.blocks.push(b);
  }
  state.text.model = model;
  if (state.text.selected && !blockById(state.text.selected)) state.text.selected = null;
  const rebuild = state.text.rebuildEditor;
  state.text.rebuildEditor = false;
  drawTextStage();
  renderTextBlocks();
  syncTextInspector({ rebuildEditor: rebuild || !editorHasFocus() });
}

async function loadTextModel() {
  if (!state.doc) return;
  const docId = state.doc.id;
  try {
    const model = await api(`/api/documents/${docId}/text`);
    if (state.doc?.id !== docId) return;
    adoptTextModel(model);
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function loadTextSvg() {
  if (!state.doc) return;
  const docId = state.doc.id;
  try {
    const text = await api(`/api/documents/${docId}/text/svg`);
    if (state.doc?.id !== docId) return;
    const parsed = new DOMParser().parseFromString(text, 'image/svg+xml');
    if (parsed.querySelector('parsererror')) throw new Error('The browser can’t display this SVG.');
    sanitize(parsed.documentElement);
    const svg = document.importNode(parsed.documentElement, true);
    svg.removeAttribute('width');
    svg.removeAttribute('height');
    if (!svg.getAttribute('viewBox')) svg.setAttribute('viewBox', state.doc.viewbox.join(' '));
    // The browser's own text rendering is hidden: the stage shows the real
    // glyph outlines instead (the server's fonts, the pen's shapes).
    for (const el of svg.querySelectorAll('text')) el.style.display = 'none';
    svg.append(svgEl('g', { class: 'fh-text-glyphs' }), svgEl('g', { class: 'fh-overlay' }));
    $('#textArtboard').replaceChildren(svg);
    state.text.svg = svg;
    if (!state.userMoved) fit(); else layoutArtboard();
    drawTextStage();
  } catch (err) {
    toast(err.message, 'error');
  }
}

function setTextStatus(text, busy = false, error = false) {
  if (state.studio !== 'text') return;
  const el = $('#renderState');
  el.className = `render-state${busy ? ' busy' : ''}${error ? ' error' : ''}`;
  el.textContent = text || (state.textEdits.length ? `${plural(state.textEdits.length, 'text edit')} · the SVG on disk is unchanged` : 'No text edits');
}

// --- studio switching ----------------------------------------------------------------------

function setStudio(studio) {
  if (!state.doc || state.studio === studio) return;
  state.studio = studio;
  $('#app').dataset.studio = studio;
  for (const b of document.querySelectorAll('#studioSeg button')) b.setAttribute('aria-checked', String(b.dataset.studio === studio));
  state.hover = null;
  if (studio === 'text') {
    stopPlot();
    if (!state.text.svg) loadTextSvg();
    if (!state.text.model) loadTextModel();
    layoutArtboard();
    drawTextStage();
    renderTextBlocks();
    syncTextInspector({ rebuildEditor: true });
    setTextStatus('');
  } else {
    $('#stage').classList.remove('text-add', 'text-move', 'text-wrap');
    if (state.text.timer && state.text.dirty) pushTextEdits().then(() => runRender());
    else if (state.text.plotStale) runRender();
    state.text.plotStale = false;
    updateRenderState();
    if (state.svg) { layoutArtboard(); drawOverlay(); }
  }
}

function setTextTool(tool) {
  state.text.tool = tool;
  for (const b of document.querySelectorAll('#textToolSeg button')) b.setAttribute('aria-checked', String(b.dataset.tool === tool));
  $('#stage').classList.toggle('text-add', tool === 'add' && state.studio === 'text');
}

// --- stage --------------------------------------------------------------------------------

function textBox(block) {
  if (block.bbox) return block.bbox;
  // A block that has no glyphs yet: about one line, from its anchor.
  const m = block.view_matrix || [1, 0, 0, 1, 0, 0];
  const size = Math.max(...block.paragraphs.flat().map((s) => s.font_size), 1);
  const [x, y] = affApply(m, block.x, block.y);
  const h = size * affScale(m);
  return [x, y - h * 0.8, h * 2, h];
}

// `overlayOnly`: just the boxes and handles (after a zoom or pan).
function drawTextStage(overlayOnly = false) {
  const svg = state.text.svg;
  const model = state.text.model;
  if (!svg) return;
  const glyphs = svg.querySelector('.fh-text-glyphs');
  const overlay = svg.querySelector('.fh-overlay');
  overlay.replaceChildren();
  const drag = state.text.drag;
  if (!overlayOnly) {
    glyphs.replaceChildren();
    for (const block of model?.blocks || []) {
      const d = model.glyphs[block.id];
      if (!d || block.deleted) continue;
      glyphs.append(svgEl('path', { d, class: `fh-glyphs${block.id === state.text.selected ? ' is-selected' : ''}`, 'data-block': block.id }));
    }
  }
  for (const path of glyphs.children) {
    const moving = drag?.kind === 'move' && drag.id === path.dataset.block;
    if (moving) path.setAttribute('transform', `translate(${drag.dx} ${drag.dy})`);
    else path.removeAttribute('transform');
  }
  if (!model) return;
  const scale = previewScaleText();
  const pad = 5 / scale;
  const rect = (block, cls) => {
    const [x, y, w, h] = textBox(block);
    const r = svgEl('rect', { class: cls, x: x - pad, y: y - pad, width: w + 2 * pad, height: h + 2 * pad, rx: 2 / scale });
    if (drag?.kind === 'move' && drag.id === block.id) r.setAttribute('transform', `translate(${drag.dx} ${drag.dy})`);
    overlay.append(r);
  };
  const hover = blockById(state.text.hover);
  if (hover && !hover.deleted && hover.id !== state.text.selected) rect(hover, 'fh-hover');
  const selected = selectedBlock();
  if (selected) {
    rect(selected, 'fh-select');
    drawWrapGuides(selected, overlay, scale);
  }
}

// The wrap width as two dashed edges, and a handle to drag it.
function drawWrapGuides(block, overlay, scale) {
  if (state.text.drag?.kind === 'move') return;
  const m = block.view_matrix || [1, 0, 0, 1, 0, 0];
  const lines = block.lines || [];
  const size = Math.max(...block.paragraphs.flat().map((s) => s.font_size), 1);
  const top = block.y - size * 0.9;
  const bottom = (lines.length ? lines[lines.length - 1].y : block.y) + size * 0.3;
  const widest = Math.max(size, ...lines.map((l) => l.width));
  const width = block.width ?? widest;
  const left = block.x - { start: 0, middle: width / 2, end: width }[block.align];
  if (block.width !== null && block.width !== undefined) {
    for (const x of [left, left + width]) {
      const [x1, y1] = affApply(m, x, top);
      const [x2, y2] = affApply(m, x, bottom);
      overlay.append(svgEl('line', { class: 'fh-wrap-guide', x1, y1, x2, y2 }));
    }
  }
  const edge = block.align === 'end' ? left : left + width;
  const [hx, hy] = affApply(m, edge, (top + bottom) / 2);
  const r = 4.5 / scale;
  overlay.append(svgEl('rect', { class: 'fh-handle', x: hx - r, y: hy - r, width: 2 * r, height: 2 * r, rx: 1.5 / scale, 'data-handle': 'wrap' }));
  state.text.handle = { x: hx, y: hy, r: r * 1.8 };
}

function previewScaleText() {
  return state.zoom * pxPerViewbox();
}

function stagePoint(clientX, clientY) {
  const svg = state.text.svg;
  const ctm = svg?.getScreenCTM();
  if (!ctm) return null;
  return new DOMPoint(clientX, clientY).matrixTransform(ctm.inverse());
}

function textBlockAt(clientX, clientY) {
  const p = stagePoint(clientX, clientY);
  const model = state.text.model;
  if (!p || !model) return null;
  const slack = 4 / previewScaleText();
  let best = null;
  for (const block of model.blocks) {
    if (block.deleted) continue;
    const [x, y, w, h] = textBox(block);
    if (p.x >= x - slack && p.x <= x + w + slack && p.y >= y - slack && p.y <= y + h + slack) {
      const area = w * h;
      if (!best || area < best.area) best = { id: block.id, area };
    }
  }
  return best ? best.id : null;
}

function onHandle(clientX, clientY) {
  const p = stagePoint(clientX, clientY);
  const handle = state.text.handle;
  return Boolean(p && handle && selectedBlock() && Math.hypot(p.x - handle.x, p.y - handle.y) <= handle.r);
}

function selectText(id, { focusEditor = false } = {}) {
  if (state.text.selected !== id) {
    state.text.selected = id;
    state.text.lastRange = null;
    state.lastRecord = { key: null, at: 0 };
    drawTextStage();
    renderTextBlocks();
    syncTextInspector({ rebuildEditor: true });
  }
  if (focusEditor) focusEditorEnd();
}

// Pointer handling for the stage while the Text studio is showing. Returns
// true when it took the event (otherwise the stage pans as usual).
function textPointerDown(e) {
  if (e.button !== 0 || !state.text.model) return false;
  const p = stagePoint(e.clientX, e.clientY);
  if (!p) return false;
  if (state.text.tool === 'add') {
    // Keep the focus where addTextAt puts it (the editor), not on the stage.
    e.preventDefault();
    addTextAt(p);
    return true;
  }
  if (onHandle(e.clientX, e.clientY)) {
    state.text.drag = { kind: 'wrap', id: state.text.selected, pointer: e.pointerId };
    $('#stage').setPointerCapture(e.pointerId);
    return true;
  }
  const id = textBlockAt(e.clientX, e.clientY);
  if (!id) return false;
  selectText(id);
  state.text.drag = { kind: 'move', id, pointer: e.pointerId, x0: p.x, y0: p.y, dx: 0, dy: 0, moved: false };
  $('#stage').setPointerCapture(e.pointerId);
  return true;
}

function textPointerMove(e) {
  const drag = state.text.drag;
  if (drag && drag.pointer === e.pointerId) {
    const p = stagePoint(e.clientX, e.clientY);
    if (!p) return true;
    if (drag.kind === 'move') {
      let dx = p.x - drag.x0;
      let dy = p.y - drag.y0;
      if (e.shiftKey) { if (Math.abs(dx) > Math.abs(dy)) dy = 0; else dx = 0; }
      if (!drag.moved && Math.hypot(dx, dy) * previewScaleText() < 3) return true;
      drag.moved = true;
      drag.dx = dx;
      drag.dy = dy;
      drawTextStage(true);
    } else {
      setWrapFromPoint(drag.id, p);
    }
    return true;
  }
  if (state.text.tool === 'add') return true;
  const stage = $('#stage');
  const handle = onHandle(e.clientX, e.clientY);
  const id = handle ? state.text.selected : textBlockAt(e.clientX, e.clientY);
  stage.classList.toggle('text-wrap', handle);
  stage.classList.toggle('text-move', !handle && id !== null);
  if (id !== state.text.hover) {
    state.text.hover = id;
    drawTextStage(true);
    highlightTextRow();
  }
  return true;
}

function textPointerUp(e) {
  const drag = state.text.drag;
  if (!drag || drag.pointer !== e.pointerId) return false;
  state.text.drag = null;
  if (drag.kind === 'move' && drag.moved && e.type === 'pointerup') {
    const block = blockById(drag.id);
    const inv = affInvert(block.view_matrix || [1, 0, 0, 1, 0, 0]);
    const ldx = inv[0] * drag.dx + inv[2] * drag.dy;
    const ldy = inv[1] * drag.dx + inv[3] * drag.dy;
    // Glyphs and box move now; the server's answer only confirms it.
    shiftBlockGeometry(block, drag.dx, drag.dy);
    updateBlock(drag.id, { x: block.x + ldx, y: block.y + ldy });
  } else {
    drawTextStage();
  }
  return true;
}

// Moves a block's glyph outlines and box locally by (dx, dy) viewBox units.
function shiftBlockGeometry(block, dx, dy) {
  if (block.bbox) block.bbox = [block.bbox[0] + dx, block.bbox[1] + dy, block.bbox[2], block.bbox[3]];
  const d = state.text.model.glyphs[block.id];
  if (d) {
    let i = 0;
    state.text.model.glyphs[block.id] = d.replace(/-?\d+(?:\.\d+)?(?:e[-+]?\d+)?/gi, (n) => (i++ % 2 === 0 ? (Number(n) + dx).toFixed(3) : (Number(n) + dy).toFixed(3)));
  }
}

function setWrapFromPoint(id, p) {
  const block = blockById(id);
  if (!block) return;
  const [lx] = affApply(affInvert(block.view_matrix || [1, 0, 0, 1, 0, 0]), p.x, p.y);
  const size = Math.max(...block.paragraphs.flat().map((s) => s.font_size), 1);
  let width = { start: lx - block.x, middle: 2 * Math.abs(lx - block.x), end: block.x - lx }[block.align];
  width = Math.max(width, size);
  updateBlock(id, { width: Number(width.toFixed(3)) }, { coalesce: 'wrap' });
}

function addTextAt(p) {
  const model = state.text.model;
  const near = selectedBlock();
  // The selected text, else the text nearest the click, gives the new text
  // its style and its layer.
  let nearest = null;
  let best = Infinity;
  for (const b of model.blocks) {
    if (b.deleted) continue;
    const [bx, by, bw, bh] = textBox(b);
    const dist = Math.hypot(Math.max(bx - p.x, 0, p.x - bx - bw), Math.max(by - p.y, 0, p.y - by - bh));
    if (dist < best) { best = dist; nearest = b; }
  }
  const source = near || nearest;
  const layer = (source && model.layers.find((l) => l.id === source.layer))
    || model.layers.find((l) => l.id === state.selected) || model.layers[0] || { id: 1, view_matrix: [1, 0, 0, 1, 0, 0] };
  const view = layer.view_matrix;
  const [x, y] = affApply(affInvert(view), p.x, p.y);
  const k = affScale(view) * pxPerViewbox();
  const template = source?.paragraphs[0][0] || state.text.lastStyle;
  const style = template ? styleOf(template) : {
    font_family: 'Helvetica, Arial, sans-serif', font_size: 0, font_weight: 'normal', font_style: 'normal',
    letter_spacing: 0, word_spacing: 0, fill: null,
  };
  if (!template) style.font_size = Number((24 / PT_PER_PX / k).toFixed(3));
  const block = {
    id: newBlockId(), source: null, layer: layer.id, x, y, align: 'start', line_height: 1.25, width: null,
    paragraphs: [[{ ...style, text: 'Text' }]], deleted: false, exact: true,
    matrix: null, view_matrix: view, lines: [], bbox: null,
  };
  record();
  model.blocks = [...model.blocks, block];
  setEdit(editOf(block));
  state.text.selected = block.id;
  setTextTool('select');
  textChanged({ rebuildEditor: true });
  focusEditorEnd(true);
}

function deleteSelectedBlock() {
  const block = selectedBlock();
  if (!block) return;
  if (block.source) {
    updateBlock(block.id, { deleted: true });
  } else {
    record();
    state.textEdits = state.textEdits.filter((e) => e.id !== block.id);
    state.text.model.blocks = state.text.model.blocks.filter((b) => b.id !== block.id);
    textChanged();
  }
  state.text.selected = null;
  syncTextInspector({ rebuildEditor: true });
  drawTextStage();
  renderTextBlocks();
}

// Drops a source block's edit: it's drawn from the SVG again.
function revertBlock(id) {
  if (!isEdited(id)) return;
  record();
  state.textEdits = state.textEdits.filter((e) => e.id !== id);
  state.text.rebuildEditor = true;
  state.text.plotStale = true;
  updateDocTitle();
  pushTextEdits();
}

// Changes the alignment without moving the paragraph: the anchor moves to
// the new side of the same box (the wrap width, or the widest line).
function setAlign(align) {
  const block = selectedBlock();
  if (!block || block.align === align) return;
  const width = block.width ?? Math.max(0, ...(block.lines || []).map((l) => l.width));
  const offset = { start: 0, middle: width / 2, end: width };
  const left = block.x - offset[block.align];
  updateBlock(block.id, { align, x: Number((left + offset[align]).toFixed(4)) });
}

function nudgeSelected(dxMm, dyMm) {
  const block = selectedBlock();
  if (!block) return;
  const vb = (dxMm * PX_PER_MM) / pxPerViewbox();
  const vby = (dyMm * PX_PER_MM) / pxPerViewbox();
  const inv = affInvert(block.view_matrix || [1, 0, 0, 1, 0, 0]);
  shiftBlockGeometry(block, vb, vby);
  updateBlock(block.id, { x: block.x + inv[0] * vb + inv[2] * vby, y: block.y + inv[1] * vb + inv[3] * vby }, { coalesce: 'nudge' });
}

// --- left panel: text blocks ------------------------------------------------------------------

function renderTextBlocks() {
  const list = $('#textBlockList');
  const model = state.text.model;
  if (!model) { list.replaceChildren(h('li', { class: 'panel-empty' }, 'Reading the text…')); return; }
  const labels = Object.fromEntries(model.layers.map((l) => [l.id, l.label]));
  const live = model.blocks.filter((b) => !b.deleted);
  $('#textBlocksAside').textContent = plural(live.length, 'block');
  const rows = model.blocks.map((block) => {
    const text = blockText(block).trim() || '(empty)';
    const badges = [];
    if (!block.source) badges.push(h('span', { class: 'badge new' }, 'New'));
    else if (block.deleted) badges.push(h('span', { class: 'badge deleted' }, 'Deleted'));
    else if (isEdited(block.id)) badges.push(h('span', { class: 'badge' }, 'Edited'));
    return h('li', {}, h('button', {
      type: 'button', class: `layer-row text-row${block.deleted ? ' is-deleted' : ''}`,
      'aria-current': String(state.text.selected === block.id), 'data-block': block.id,
      onclick: () => (block.deleted ? revertBlock(block.id) : selectText(block.id)),
      title: block.deleted ? 'Deleted. Click to bring it back.' : undefined,
      onmouseenter: () => { state.text.hover = block.id; drawTextStage(true); },
      onmouseleave: () => { state.text.hover = null; drawTextStage(true); },
    },
    h('span', { class: 'layer-text' }, text),
    h('span', { class: 'layer-side' }, ...badges),
    h('span', { class: 'layer-meta' }, labels[block.layer] || `Layer ${block.layer}`)));
  });
  list.replaceChildren(...rows);
}

function highlightTextRow() {
  for (const row of document.querySelectorAll('.text-row')) {
    row.style.background = row.dataset.block === state.text.hover && state.text.hover ? 'var(--accent-soft)' : '';
  }
}

// --- the editor: paragraphs of styled spans in a contenteditable -----------------------------

const editorEl = () => $('#textEditor');
const editorHasFocus = () => Boolean(editorEl() && document.activeElement === editorEl());

function cssForSpan(span, base) {
  const size = clamp(14 * (span.font_size / (base || span.font_size || 1)), 9, 30);
  const em = (v) => (span.font_size ? v / span.font_size : 0);
  return [
    `font-family:${span.font_family}`,
    `font-weight:${span.font_weight}`,
    `font-style:${span.font_style}`,
    `font-size:${size.toFixed(1)}px`,
    span.letter_spacing ? `letter-spacing:${em(span.letter_spacing).toFixed(3)}em` : '',
    span.word_spacing ? `word-spacing:${em(span.word_spacing).toFixed(3)}em` : '',
  ].filter(Boolean).join(';');
}

function renderEditor(block) {
  const editor = editorEl();
  if (!editor) return;
  const base = Math.max(...block.paragraphs.flat().map((s) => s.font_size), 1);
  editor.replaceChildren(...block.paragraphs.map((spans) => {
    const p = h('div', { class: 'p' });
    const visible = spans.filter((s) => s.text);
    if (!visible.length) {
      p.dataset.style = JSON.stringify(styleOf(spans[0]));
      p.append(h('br'));
      return p;
    }
    for (const span of visible) {
      const el = h('span', { 'data-style': JSON.stringify(styleOf(span)), style: cssForSpan(span, base) });
      el.textContent = span.text;
      p.append(el);
    }
    return p;
  }));
}

// The editor's DOM as paragraphs. Tolerates what contenteditable makes of
// it (text typed straight into a paragraph, stray <br>s, nested spans).
function readEditor(block) {
  const editor = editorEl();
  const fallback = styleOf(block.paragraphs[0][0]);
  const groups = [];
  let open = null;
  for (const node of editor.childNodes) {
    const isPara = node.nodeType === 1 && (node.tagName === 'DIV' || node.tagName === 'P');
    if (isPara) { groups.push([node]); open = null; } else {
      if (!open) { open = []; groups.push(open); }
      open.push(node);
    }
  }
  if (!groups.length) groups.push([]);
  let last = fallback;
  const paragraphs = groups.map((nodes) => {
    const spans = [];
    const visit = (node, style) => {
      if (node.nodeType === 3) { spans.push({ ...style, text: node.data.replace(/ /g, ' ').replace(/[\n\r\t]/g, ' ') }); return; }
      if (node.nodeType !== 1 || node.tagName === 'BR') return;
      let s = style;
      if (node.dataset?.style) { try { s = { ...style, ...JSON.parse(node.dataset.style) }; } catch { /* keep */ } }
      for (const child of node.childNodes) visit(child, s);
    };
    const first = nodes[0];
    let paraStyle = last;
    if (first?.nodeType === 1 && first.dataset?.style) { try { paraStyle = { ...last, ...JSON.parse(first.dataset.style) }; } catch { /* keep */ } }
    for (const node of nodes) visit(node, paraStyle);
    const merged = mergeSpans(spans.length ? spans : [{ ...paraStyle, text: '' }]);
    last = styleOf(merged[merged.length - 1]);
    return merged;
  });
  return { paragraphs, groups };
}

function isCanonical() {
  for (const p of editorEl().childNodes) {
    if (p.nodeType !== 1 || p.tagName !== 'DIV' || !p.classList.contains('p')) return false;
    const kids = [...p.childNodes];
    if (kids.length === 1 && kids[0].nodeType === 1 && kids[0].tagName === 'BR') continue;
    for (const k of kids) {
      if (k.nodeType !== 1 || k.tagName !== 'SPAN' || !k.dataset.style) return false;
      if (k.childNodes.length !== 1 || k.firstChild.nodeType !== 3) return false;
    }
  }
  return true;
}

// Selection as {p, o} paragraph/character offsets, so it survives a re-render.
function editorOffsets(groups) {
  const sel = window.getSelection();
  const editor = editorEl();
  if (!sel?.rangeCount || !editor?.contains(sel.anchorNode)) return null;
  const range = sel.getRangeAt(0);
  groups = groups || readEditor(selectedBlock()).groups;
  const point = (node, offset) => {
    if (node === editor) {
      const child = editor.childNodes[Math.min(offset, editor.childNodes.length - 1)];
      const p = Math.max(0, groups.findIndex((g) => g.includes(child)));
      return offset >= editor.childNodes.length ? { p: groups.length - 1, o: Infinity } : { p, o: 0 };
    }
    let p = groups.findIndex((g) => g.some((n) => n === node || n.contains(node)));
    if (p < 0) p = 0;
    const r = document.createRange();
    const first = groups[p][0];
    if (!first) return { p, o: 0 };
    r.setStartBefore(first);
    r.setEnd(node, offset);
    return { p, o: r.toString().length };
  };
  return { start: point(range.startContainer, range.startOffset), end: point(range.endContainer, range.endOffset) };
}

function setEditorOffsets(offs) {
  const editor = editorEl();
  if (!editor || !offs) return;
  const place = ({ p, o }) => {
    const para = editor.childNodes[Math.min(p, editor.childNodes.length - 1)];
    if (!para) return [editor, 0];
    const walker = document.createTreeWalker(para, NodeFilter.SHOW_TEXT);
    let left = o;
    let node = walker.nextNode();
    let lastText = null;
    while (node) {
      if (left <= node.data.length) return [node, left];
      left -= node.data.length;
      lastText = node;
      node = walker.nextNode();
    }
    return lastText ? [lastText, lastText.data.length] : [para, 0];
  };
  const range = document.createRange();
  const [sn, so] = place(offs.start);
  const [en, eo] = place(offs.end);
  range.setStart(sn, so);
  range.setEnd(en, eo);
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(range);
}

// Focuses the editor with the caret at the end, or with all the text
// selected (so typing replaces a new block's placeholder).
function focusEditorEnd(selectAll = false) {
  {
    const editor = editorEl();
    if (!editor) return;
    editor.focus();
    const walker = document.createTreeWalker(editor, NodeFilter.SHOW_TEXT);
    const first = walker.nextNode();
    let last = first;
    for (let n = first; n; n = walker.nextNode()) last = n;
    const range = document.createRange();
    if (first) {
      range.setStart(selectAll ? first : last, selectAll ? 0 : last.data.length);
      range.setEnd(last, last.data.length);
    } else {
      range.selectNodeContents(editor);
      range.collapse(false);
    }
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    state.text.lastRange = selectAll ? editorOffsets() : null;
  }
}

const orderedOffsets = (offs) => {
  const before = (a, b) => a.p < b.p || (a.p === b.p && a.o <= b.o);
  return before(offs.start, offs.end) ? offs : { start: offs.end, end: offs.start };
};

// Splits spans so [start, end) of the block (paragraph/char offsets) is its
// own run of spans, then applies `change` (an object, or span => object) to it.
function styleRange(paragraphs, offs, change) {
  const { start, end } = orderedOffsets(offs);
  return paragraphs.map((spans, pi) => {
    if (pi < start.p || pi > end.p) return spans;
    const from = pi === start.p ? start.o : 0;
    const to = pi === end.p ? Math.min(end.o, paragraphLength(spans)) : Infinity;
    const out = [];
    let pos = 0;
    for (const span of spans) {
      const a = pos;
      const b = pos + span.text.length;
      pos = b;
      const cut = [Math.max(a, Math.min(from, b)), Math.max(a, Math.min(to, b))];
      const pieces = [[a, cut[0], false], [cut[0], cut[1], true], [cut[1], b, false]];
      for (const [x, y, inside] of pieces) {
        if (y <= x) continue;
        const piece = { ...span, text: span.text.slice(x - a, y - a) };
        out.push(inside ? { ...piece, ...(typeof change === 'function' ? change(piece) : change) } : piece);
      }
      if (!span.text && spans.length === 1) out.push(from === 0 ? { ...span, ...(typeof change === 'function' ? change(span) : change) } : span);
    }
    return mergeSpans(out.length ? out : spans);
  });
}

// Replaces [start, end) with `text` (newlines start new paragraphs), in
// the style of the text just before the start.
function replaceRange(paragraphs, offs, text) {
  const { start, end } = orderedOffsets(offs);
  const flat = paragraphs.map((spans) => spans.map((s) => ({ ...s })));
  const splitAt = (spans, o) => {
    const left = [];
    const right = [];
    let pos = 0;
    for (const span of spans) {
      const a = pos;
      const b = pos + span.text.length;
      pos = b;
      if (b <= o) left.push(span);
      else if (a >= o) right.push(span);
      else { left.push({ ...span, text: span.text.slice(0, o - a) }); right.push({ ...span, text: span.text.slice(o - a) }); }
    }
    return [left, right];
  };
  const [head] = splitAt(flat[start.p], start.o);
  const [, tail] = splitAt(flat[end.p], Math.min(end.o, paragraphLength(flat[end.p])));
  const styleSource = head.filter((s) => s.text).pop() || flat[start.p][0];
  const style = styleOf(styleSource);
  const lines = text.replace(/\r\n?/g, '\n').split('\n');
  const made = lines.map((line) => (line ? [{ ...style, text: line }] : []));
  made[0] = [...head, ...made[0]];
  const lastIndex = made.length - 1;
  const caret = { p: start.p + lastIndex, o: paragraphLength(made[lastIndex]) };
  made[lastIndex] = [...made[lastIndex], ...tail];
  const fixed = made.map((spans) => mergeSpans(spans.length ? spans : [{ ...style, text: '' }]));
  return { paragraphs: [...flat.slice(0, start.p), ...fixed, ...flat.slice(end.p + 1)], caret };
}

function onEditorInput(e) {
  if (e?.isComposing) return;
  const block = selectedBlock();
  if (!block) return;
  const { paragraphs, groups } = readEditor(block);
  const canonical = isCanonical();
  const offs = canonical ? null : editorOffsets(groups);
  updateBlock(block.id, { paragraphs }, { coalesce: 'type', fromEditor: true });
  if (!canonical) {
    renderEditor(selectedBlock());
    setEditorOffsets(offs);
  }
}

function editText(text) {
  const block = selectedBlock();
  if (!block) return;
  const current = readEditor(block);
  const offs = editorOffsets(current.groups) || { start: { p: 0, o: 0 }, end: { p: 0, o: 0 } };
  const { paragraphs, caret } = replaceRange(current.paragraphs, offs, text);
  updateBlock(block.id, { paragraphs }, { coalesce: text === '\n' ? null : 'type', fromEditor: true });
  renderEditor(selectedBlock());
  setEditorOffsets({ start: caret, end: caret });
}

function onEditorKeydown(e) {
  const mod = e.metaKey || e.ctrlKey;
  const key = e.key.toLowerCase();
  if (e.key === 'Enter' && !mod) { e.preventDefault(); editText('\n'); return; }
  if (e.key === 'Escape') { e.preventDefault(); editorEl().blur(); return; }
  if (mod && key === 'b') { e.preventDefault(); toggleBold(); return; }
  if (mod && key === 'i') { e.preventDefault(); toggleItalic(); return; }
  if (mod && key === 'z') { e.preventDefault(); if (e.shiftKey) redo(); else undo(); return; }
  if (mod && key === 'y') { e.preventDefault(); redo(); return; }
  if (mod && (key === '=' || key === '+' || key === '-')) { e.preventDefault(); stepSize(key === '-' ? -1 : 1); }
}

function onEditorPaste(e) {
  e.preventDefault();
  const text = e.clipboardData?.getData('text/plain') || '';
  if (text) editText(text);
}

// Where a style change applies: the selected letters, or the whole block
// when nothing is selected.
function styleTarget() {
  const block = selectedBlock();
  if (!block) return null;
  let offs = editorHasFocus() ? editorOffsets() : state.text.lastRange;
  if (offs && offs.start.p === offs.end.p && offs.start.o === offs.end.o) offs = null;
  return { block, offs };
}

function applyStyle(change, coalesce = null) {
  const target = styleTarget();
  if (!target) return;
  const { block, offs } = target;
  const paragraphs = offs
    ? styleRange(block.paragraphs, offs, change)
    : block.paragraphs.map((spans) => mergeSpans(spans.map((s) => ({ ...s, ...(typeof change === 'function' ? change(s) : change) }))));
  const sample = offs ? spanAt(paragraphs, orderedOffsets(offs).start, true) : paragraphs[0][0];
  state.text.lastStyle = styleOf(sample);
  updateBlock(block.id, { paragraphs }, { coalesce: coalesce ? `style:${coalesce}` : null, fromEditor: true });
  renderEditor(selectedBlock());
  if (offs) {
    state.text.lastRange = offs;
    setEditorOffsets(offs);
  }
  syncTextInspector({ rebuildEditor: false });
}

function spanAt(paragraphs, { p, o }, after = false) {
  const spans = paragraphs[Math.min(p, paragraphs.length - 1)];
  let pos = 0;
  for (const span of spans) {
    const end = pos + span.text.length;
    if (after ? o < end : o <= end) return span;
    pos = end;
  }
  return spans[spans.length - 1];
}

// The style the toolbar shows: at the start of the selection, else the block's first.
function currentStyle() {
  const target = styleTarget();
  if (!target) return null;
  return target.offs ? spanAt(target.block.paragraphs, orderedOffsets(target.offs).start, true) : target.block.paragraphs[0][0];
}

function toggleBold() {
  const s = currentStyle();
  if (s) applyStyle({ font_weight: isBold(s.font_weight) ? 'normal' : 'bold' });
}

function toggleItalic() {
  const s = currentStyle();
  if (s) applyStyle({ font_style: s.font_style === 'normal' ? 'italic' : 'normal' });
}

function stepSize(direction) {
  applyStyle((span) => ({ font_size: Number((span.font_size * (direction > 0 ? 1.1 : 1 / 1.1)).toFixed(3)) }), 'size');
}

document.addEventListener('selectionchange', () => {
  if (!editorHasFocus()) return;
  const offs = editorOffsets();
  if (offs) state.text.lastRange = offs;
  syncTextInspector({ rebuildEditor: false });
});

// --- inspector ---------------------------------------------------------------------------------

const textSyncers = [];

function typeNumber({ label, unit, step, min, max, digits = 1, read, write, title }) {
  const input = h('input', { type: 'text', inputmode: 'decimal', class: 'num', 'aria-label': `${label} (${unit})`, title });
  const commit = (coalesce) => {
    const v = parseNumber(input.value);
    if (v === null) { sync(); return; }
    write(clamp(v, min, max), coalesce);
  };
  input.addEventListener('change', () => commit(null));
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); commit(null); input.select(); }
    if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
      e.preventDefault();
      const base = parseNumber(input.value) ?? 0;
      const next = clamp(base + (e.key === 'ArrowUp' ? 1 : -1) * step * (e.shiftKey ? 10 : 1), min, max);
      input.value = fmt(next, digits);
      write(Number(next.toFixed(digits + 2)), 'arrow');
    }
  });
  // Keep the editor's selection when clicking into the field.
  const wrap = h('label', { class: 'type-num' }, h('span', {}, label), h('div', { class: 'num-wrap' }, input, h('span', { class: 'num-unit' }, unit)));
  function sync() {
    const v = read();
    input.disabled = v === null;
    if (document.activeElement !== input) input.value = v === null ? '' : fmt(v, digits);
  }
  textSyncers.push(sync);
  return wrap;
}

function buildTextInspector() {
  textSyncers.length = 0;
  const root = $('#textInspector');

  const title = h('div', { class: 'insp-target' });
  const note = h('p', { class: 'insp-note' });
  const revertBtn = h('button', { type: 'button', class: 'btn small', title: 'Drop the edits to this text and use it as it is in the SVG' }, 'Revert to original');
  const deleteBtn = h('button', { type: 'button', class: 'btn small ghost', title: 'Remove this text (Delete)' }, 'Delete');
  revertBtn.addEventListener('click', () => revertBlock(state.text.selected));
  deleteBtn.addEventListener('click', deleteSelectedBlock);
  const actions = h('div', { class: 'insp-actions' }, revertBtn, deleteBtn);
  const head = h('div', { class: 'insp-head' }, title, note, actions);

  // --- type: font, weight, bold/italic, size, spacing
  const family = h('input', { type: 'text', class: 'type-input', list: 'fontFamilies', 'aria-label': 'Font', placeholder: 'Font family', spellcheck: 'false' });
  family.addEventListener('focus', loadFontFamilies, { once: true });
  family.addEventListener('change', () => { if (family.value.trim()) applyStyle({ font_family: family.value.trim() }); });
  family.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); family.dispatchEvent(new Event('change')); } });
  const weight = h('select', { class: 'type-select grow', 'aria-label': 'Weight' }, ...WEIGHTS.map(([v, t]) => h('option', { value: v }, t)));
  weight.addEventListener('change', () => applyStyle({ font_weight: weight.value }));
  const bold = h('button', { type: 'button', class: 'type-toggle', title: 'Bold (⌘B)', 'aria-label': 'Bold', style: 'font-weight:800' }, 'B');
  const italic = h('button', { type: 'button', class: 'type-toggle', title: 'Italic (⌘I)', 'aria-label': 'Italic', style: 'font-style:italic;font-family:Georgia,serif' }, 'I');
  for (const b of [bold, italic]) b.addEventListener('mousedown', (e) => e.preventDefault()); // keep the editor's selection
  bold.addEventListener('click', toggleBold);
  italic.addEventListener('click', toggleItalic);

  const k = () => (selectedBlock() ? pxPerLocal(selectedBlock()) : 1);
  const size = typeNumber({
    label: 'Size', unit: 'pt', step: 1, min: 0.5, max: 5000, digits: 1,
    read: () => { const s = currentStyle(); return s ? s.font_size * k() * PT_PER_PX : null; },
    write: (pt, co) => applyStyle({ font_size: Number((pt / PT_PER_PX / k()).toFixed(4)) }, co && 'size'),
  });
  const letter = typeNumber({
    label: 'Letter spacing', unit: 'mm', step: 0.1, min: -50, max: 500, digits: 2,
    title: 'Extra space after every letter',
    read: () => { const s = currentStyle(); return s ? (s.letter_spacing * k()) / PX_PER_MM : null; },
    write: (mm, co) => applyStyle({ letter_spacing: Number(((mm * PX_PER_MM) / k()).toFixed(4)) }, co && 'letter'),
  });
  const word = typeNumber({
    label: 'Word spacing', unit: 'mm', step: 0.1, min: -50, max: 500, digits: 2,
    title: 'Extra space after every space, on top of the letter spacing',
    read: () => { const s = currentStyle(); return s ? (s.word_spacing * k()) / PX_PER_MM : null; },
    write: (mm, co) => applyStyle({ word_spacing: Number(((mm * PX_PER_MM) / k()).toFixed(4)) }, co && 'word'),
  });

  const editor = h('div', {
    class: 'text-editor', id: 'textEditor', contenteditable: 'true', spellcheck: 'true',
    role: 'textbox', 'aria-multiline': 'true', 'aria-label': 'Text',
  });
  editor.addEventListener('input', onEditorInput);
  editor.addEventListener('compositionend', onEditorInput);
  editor.addEventListener('keydown', onEditorKeydown);
  editor.addEventListener('paste', onEditorPaste);
  editor.addEventListener('drop', (e) => e.preventDefault());
  const scope = h('p', { class: 'scope-note' });

  const typeSection = h('section', { class: 'insp-section' },
    h('div', { class: 'sec-head' }, h('h3', {}, 'Text')),
    h('div', { class: 'type-bar' },
      editor,
      scope,
      family,
      h('div', { class: 'type-row' }, weight, bold, italic),
      h('div', { class: 'type-row' }, size, letter, word)));

  textSyncers.push(() => {
    const s = currentStyle();
    const target = styleTarget();
    scope.textContent = target?.offs ? 'Style changes apply to the selected letters.' : 'Select letters to style them; with nothing selected, changes apply to the whole text.';
    if (!s) return;
    if (document.activeElement !== family) family.value = s.font_family;
    const w = WEIGHTS.some(([v]) => v === String(s.font_weight)) ? String(s.font_weight) : (isBold(s.font_weight) ? 'bold' : 'normal');
    weight.value = w === '400' ? 'normal' : w === '700' ? 'bold' : w;
    bold.setAttribute('aria-pressed', String(isBold(s.font_weight)));
    italic.setAttribute('aria-pressed', String(s.font_style !== 'normal'));
  });

  // --- paragraph: alignment, line spacing, wrap, layer
  const alignSeg = h('div', { class: 'seg full', role: 'radiogroup', 'aria-label': 'Alignment' },
    ...ALIGN_LABELS.map(([value, text, hint]) => h('button', {
      type: 'button', role: 'radio', 'data-value': value, title: hint,
      onclick: () => setAlign(value),
    }, text)));
  const lineHeight = typeNumber({
    label: 'Line spacing', unit: '×', step: 0.05, min: 0.1, max: 20, digits: 2,
    title: 'Distance between lines, times the largest letter size on the line',
    read: () => selectedBlock()?.line_height ?? null,
    write: (v, co) => { const b = selectedBlock(); if (b) updateBlock(b.id, { line_height: v }, { coalesce: co && 'line' }); },
  });
  const wrapToggle = h('input', { type: 'checkbox', role: 'switch', id: 'wrapSwitch' });
  wrapToggle.addEventListener('change', () => {
    const b = selectedBlock();
    if (!b) return;
    if (!wrapToggle.checked) { updateBlock(b.id, { width: null }); return; }
    const widest = Math.max(...(b.lines || []).map((l) => l.width), 0);
    const fallback = (80 * PX_PER_MM) / pxPerLocal(b);
    updateBlock(b.id, { width: Number((widest > 0 ? widest : fallback).toFixed(3)) });
  });
  const wrapWidth = typeNumber({
    label: 'Width', unit: 'mm', step: 1, min: 1, max: 100000, digits: 1,
    title: 'Lines break between words to stay inside this width. Drag the handle on the page too.',
    read: () => { const b = selectedBlock(); return b && b.width !== null ? (b.width * pxPerLocal(b)) / PX_PER_MM : null; },
    write: (mm, co) => { const b = selectedBlock(); if (b) updateBlock(b.id, { width: Number(((mm * PX_PER_MM) / pxPerLocal(b)).toFixed(4)) }, { coalesce: co && 'wrap' }); },
  });
  const layerSelect = h('select', { class: 'type-select grow', 'aria-label': 'Layer' });
  layerSelect.addEventListener('change', () => {
    const b = selectedBlock();
    const model = state.text.model;
    const target = model?.layers.find((l) => String(l.id) === layerSelect.value);
    if (!b || !target || b.source) return;
    // Same place on the page, in the new layer's coordinates.
    const [vx, vy] = affApply(b.view_matrix, b.x, b.y);
    const [x, y] = affApply(affInvert(target.view_matrix), vx, vy);
    b.view_matrix = target.view_matrix;
    updateBlock(b.id, { layer: target.id, x, y });
  });
  const layerNote = h('p', { class: 'field-hint' });

  const paraSection = h('section', { class: 'insp-section' },
    h('div', { class: 'sec-head' }, h('h3', {}, 'Paragraph')),
    h('div', { class: 'sec-body' },
      field('Alignment', null, alignSeg),
      h('div', { class: 'type-row' }, lineHeight),
      h('label', { class: 'switch-row', for: 'wrapSwitch' },
        h('span', { class: 'field-label' }, 'Wrap to a width'),
        h('span', { class: 'switch' }, wrapToggle, h('span')),
        h('span', { class: 'field-hint' }, 'Lines break between words to fit.')),
      h('div', { class: 'type-row' }, wrapWidth),
      field('Layer', null, h('div', { class: 'type-row' }, layerSelect), layerNote)));

  textSyncers.push(() => {
    const b = selectedBlock();
    if (!b) return;
    for (const btn of alignSeg.children) btn.setAttribute('aria-checked', String(btn.dataset.value === b.align));
    wrapToggle.checked = b.width !== null && b.width !== undefined;
    wrapWidth.hidden = !wrapToggle.checked;
    const layers = state.text.model?.layers || [];
    layerSelect.replaceChildren(...layers.map((l) => h('option', { value: String(l.id) }, l.label)));
    layerSelect.value = String(b.layer);
    layerSelect.disabled = Boolean(b.source);
    layerNote.textContent = b.source ? 'Text from the SVG stays in its layer.' : '';
  });

  // --- nothing selected: help, conflicts
  const idle = h('section', { class: 'insp-section' });
  const foot = h('div', { class: 'insp-foot' },
    h('button', { type: 'button', class: 'btn small', onclick: saveEditedSvg, title: 'Write the SVG with your text edits to a new file. The original stays as it is.' }, 'Save edited SVG as…'));

  textSyncers.push(() => {
    const b = selectedBlock();
    typeSection.hidden = !b;
    paraSection.hidden = !b;
    actions.hidden = !b;
    idle.hidden = Boolean(b);
    if (!b) {
      title.replaceChildren('Text');
      note.textContent = state.textEdits.length
        ? `${plural(state.textEdits.length, 'text edit')}. They’re kept in the project; the SVG on disk is unchanged.`
        : 'Edits are kept in the project; the SVG on disk is never changed.';
      const conflicts = state.text.model?.conflicts || [];
      idle.replaceChildren(
        h('p', { class: 'field-hint' }, 'Click a text on the page (or in the list) to edit it. Choose Add text, then click on the page, to write new text.'),
        ...(conflicts.length ? [h('p', { class: 'note warn', style: 'margin-top:10px' },
          `${plural(conflicts.length, 'edit')} no longer match the SVG, which changed since they were made: `,
          conflicts.map((c) => `“${blockText(c).slice(0, 40)}”`).join(', '), '. ',
          h('button', { type: 'button', class: 'btn small', style: 'margin-top:6px', onclick: discardConflicts }, 'Discard them'))] : []));
      return;
    }
    const edited = isEdited(b.id);
    title.replaceChildren(b.source ? 'Text from the SVG' : 'New text',
      ...(b.source && edited ? [h('span', { class: 'badge' }, 'Edited')] : []),
      ...(!b.source ? [h('span', { class: 'badge new' }, 'New')] : []));
    note.textContent = !b.exact && !edited
      ? 'This text places some letters one by one. Editing it lays it out again, so it may shift slightly.'
      : (b.source ? (edited ? 'Edited here. The SVG on disk is unchanged.' : 'As it is in the SVG.') : 'Added here. It’s written into the edited SVG and the plot.');
    revertBtn.hidden = !b.source || !edited;
  });

  root.replaceChildren(head, typeSection, paraSection, idle, foot);
}

function syncTextInspector({ rebuildEditor = false } = {}) {
  if (!$('#textEditor')) return;
  const block = selectedBlock();
  if (rebuildEditor && block) renderEditor(block);
  if (!block) editorEl().replaceChildren();
  for (const sync of textSyncers) sync();
}

async function loadFontFamilies() {
  if (state.text.families) return;
  try {
    const res = await api('/api/font-families');
    state.text.families = res.families;
    $('#fontFamilies').replaceChildren(...res.families.map((f) => h('option', { value: f })));
  } catch { /* the field still takes any name */ }
}

function discardConflicts() {
  const ids = new Set((state.text.model?.conflicts || []).map((c) => c.id));
  if (!ids.size) return;
  record();
  state.textEdits = state.textEdits.filter((e) => !ids.has(e.id));
  state.text.plotStale = true;
  updateDocTitle();
  pushTextEdits();
}

async function saveEditedSvg() {
  if (!state.doc) return;
  if (state.text.dirty) await pushTextEdits();
  try {
    if (state.meta?.dialogs) {
      const res = await api(`/api/documents/${state.doc.id}/text/save`, { method: 'POST' });
      if (res.path) toast(`Saved ${basename(res.path)}.`);
      return;
    }
    const text = await api(`/api/documents/${state.doc.id}/text/svg`);
    const name = `${state.doc.name.replace(/\.svg$/i, '')}-edited.svg`;
    const saved = await download(name, text, 'image/svg+xml');
    if (saved) toast(`Saved ${typeof saved === 'string' ? basename(saved) : name}.`);
  } catch (err) {
    toast(err.message, 'error');
  }
}

// --- hooks called from app.js ----------------------------------------------------------------------

// A document was just shown (a new file, or a project being opened).
function textDocumentAdopted(desc) {
  clearTimeout(state.text.timer);
  Object.assign(state.text, { model: null, svg: null, selected: null, hover: null, drag: null, dirty: false, plotStale: false, lastRange: null });
  state.text.seq += 1;
  $('#textArtboard').replaceChildren();
  $('#studioSeg').hidden = false;
  if (state.textEdits.length && !desc.text_edited) {
    // A project whose SVG had to be located again: the new document has no
    // edits yet, so send them.
    pushTextEdits();
  } else if (desc.text_conflicts) {
    toast(`${plural(desc.text_conflicts, 'text edit')} no longer match the SVG, which changed since. They’re kept; see the Text studio.`);
  }
  if (state.studio === 'text') {
    loadTextSvg();
    if (!state.text.pushing) loadTextModel();
    renderTextBlocks();
    syncTextInspector({ rebuildEditor: true });
  }
}

function textDocumentClosed() {
  clearTimeout(state.text.timer);
  state.textEdits = [];
  Object.assign(state.text, { model: null, svg: null, selected: null, hover: null, drag: null, dirty: false, plotStale: false });
  state.text.seq += 1;
  $('#textArtboard').replaceChildren();
  $('#studioSeg').hidden = true;
  if (state.studio === 'text') {
    state.studio = 'plot';
    $('#app').dataset.studio = 'plot';
  }
}

// Undo/redo changed state.textEdits: show it, and let the server redo the layout.
function textEditsRestored() {
  const model = state.text.model;
  if (model) {
    for (const edit of state.textEdits) {
      const i = model.blocks.findIndex((b) => b.id === edit.id);
      if (i >= 0) model.blocks[i] = { ...model.blocks[i], ...clone(edit) };
      else model.blocks.push({ ...clone(edit), exact: true, matrix: null, lines: [], bbox: null, view_matrix: model.layers.find((l) => l.id === edit.layer)?.view_matrix || [1, 0, 0, 1, 0, 0] });
    }
    model.blocks = model.blocks.filter((b) => b.source || state.textEdits.some((e) => e.id === b.id));
  }
  state.text.rebuildEditor = true;
  state.text.plotStale = true;
  drawTextStage();
  renderTextBlocks();
  syncTextInspector({ rebuildEditor: true });
  pushTextEdits();
}

function textFontsChanged() {
  if (state.text.model) loadTextModel();
}

// Keys for the Text studio when not typing in a field. True when handled.
function textKeydown(e) {
  const mod = e.metaKey || e.ctrlKey;
  const key = e.key.toLowerCase();
  if (e.key === 'Escape') {
    if (state.text.tool === 'add') setTextTool('select'); else selectText(null);
    return true;
  }
  if (mod || e.altKey) return false;
  if ((e.key === 'Delete' || e.key === 'Backspace') && selectedBlock()) { e.preventDefault(); deleteSelectedBlock(); return true; }
  if (e.key === 'Enter' && selectedBlock()) { e.preventDefault(); focusEditorEnd(); return true; }
  if (key === 't') { setTextTool('add'); return true; }
  if (key === 'v') { setTextTool('select'); return true; }
  const step = e.shiftKey ? 5 : 0.5;
  const arrows = { arrowleft: [-step, 0], arrowright: [step, 0], arrowup: [0, -step], arrowdown: [0, step] };
  if (arrows[key] && selectedBlock()) { e.preventDefault(); nudgeSelected(...arrows[key]); return true; }
  return false;
}

function bindTextStudio() {
  for (const b of document.querySelectorAll('#studioSeg button')) b.addEventListener('click', () => setStudio(b.dataset.studio));
  for (const b of document.querySelectorAll('#textToolSeg button')) b.addEventListener('click', () => setTextTool(b.dataset.tool));
  $('#app').dataset.studio = state.studio;
  for (const b of document.querySelectorAll('#studioSeg button')) b.setAttribute('aria-checked', String(b.dataset.studio === state.studio));
  setTextTool('select');
  buildTextInspector();
  syncTextInspector();
}

bindTextStudio();
