// FontHatch for Affinity — turn the selected text and filled shapes into
// pen-plotter strokes (hatch fill or single-stroke font), drawn back into the
// document as curves.
//
// Needs FontHatch running on this Mac (FontHatch.app, or `fonthatch-web`),
// and Affinity's scripting allowed to access files on the Desktop and the
// network. See affinity/README.md.
//
// How it works: the selection is exported as an SVG into ~/Desktop/FontHatch
// (the only place Affinity scripts may write), FontHatch hatches it with the
// same engine as its CLI and answers the strokes as coordinates relative to
// that export, and this script lays them over the selection as two curves
// (fill, and contour when it's on a pen of its own).
'use strict';

const FONTHATCH_URL = 'http://localhost:8765/api/affinity';

const FILLS = ['spiraling', 'concentric', 'lines', 'crosshatch', 'zigzag', 'glyph_fill'];
const FILL_LABELS = ['Spiraling', 'Concentric', 'Lines', 'Crosshatch', 'Zigzag', 'Glyph fill'];
const FONTS = ['futural', 'futuram', 'rowmans', 'rowmand', 'timesr', 'scripts', 'cursive', 'gothiceng'];
const FONT_LABELS = ['Futura light', 'Futura medium', 'Roman simplex', 'Roman duplex', 'Times roman', 'Script', 'Cursive', 'Gothic English'];

const { Document, FileExportOptions, FileExportArea } = require('/document.js');
const { Application } = require('/application.js');
const { HttpRequest, RequestMethod } = require('/network.js');
const { Dialog, DialogResult } = require('/dialog.js');
const { CurveBuilder, PolyCurve } = require('/geometry.js');
const { PolyCurveNodeDefinition } = require('/nodes.js');
const { AddChildNodesCommandBuilder, NodeChildType } = require('/commands.js');
const { RGBA8 } = require('/colours.js');
const { LineStyleDescriptor } = require('/linestyle.js');

class Stop extends Error {}

function tell(message) {
  if (typeof alert === 'function') alert(message);
  else Application.alert(message, 'FontHatch');
}

// --- talking to FontHatch ------------------------------------------------------

function get(path, params) {
  const query = Object.keys(params || {})
    .map((k) => encodeURIComponent(k) + '=' + encodeURIComponent(params[k]))
    .join('&');
  const req = HttpRequest.create(FONTHATCH_URL + path + (query ? '?' + query : ''), RequestMethod.Get);
  req.setTimeoutInSec(300);
  const result = req.do();
  const response = result && result.response;
  if (!response || response.content === undefined || response.content === null) {
    throw new Stop(
      "Couldn't reach FontHatch on localhost:8765.\n\n" +
        'Open FontHatch.app (or run `fonthatch-web --no-browser`) and try again. ' +
        'If it is running, check that Affinity scripts may access the network ' +
        '(Settings › Scripting).' + (result && result.reason ? '\n\n' + result.reason : '')
    );
  }
  const status = response.statusCode && response.statusCode.value;
  let body;
  try {
    body = JSON.parse(String(response.content));
  } catch (e) {
    throw new Stop('FontHatch sent an answer this script could not read (status ' + status + ').');
  }
  if (status !== 200) throw new Stop('FontHatch: ' + (body.error || 'error ' + status));
  return body;
}

// --- the selection -------------------------------------------------------------

function selectedNodes(doc) {
  const nodes = doc.selection.nodes;
  const list = typeof nodes.toArray === 'function' ? nodes.toArray() : Array.from(nodes);
  if (!list.length) throw new Stop('Select the text or shapes to turn into plotter strokes first.');
  return list;
}

function boxOf(node) {
  // The box Affinity exports for a selection is its visible box; fall back
  // to the geometric one where that isn't available.
  for (const get of [() => node.spreadVisibleBox, () => node.getSpreadBaseBox(), () => node.spreadBaseBox]) {
    try {
      const box = get();
      if (box && box.width >= 0) return box;
    } catch (e) {
      /* try the next one */
    }
  }
  throw new Stop("Couldn't measure the selection.");
}

function selectionBox(nodes) {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const node of nodes) {
    const b = boxOf(node);
    x0 = Math.min(x0, b.x);
    y0 = Math.min(y0, b.y);
    x1 = Math.max(x1, b.x + b.width);
    y1 = Math.max(y1, b.y + b.height);
  }
  if (!(x1 > x0 && y1 > y0)) throw new Stop('The selection has no size.');
  return { x: x0, y: y0, width: x1 - x0, height: y1 - y0 };
}

function exportSelection(doc) {
  const name = 'affinity-' + Date.now() + '.svg';
  const folder = get('/ping').folder; // FontHatch makes sure the folder exists
  const path = folder + '/' + name;
  const options = FileExportOptions.createWithPresetName('SVG (for export)');
  const records = doc.export(path, options, FileExportArea.createForSelection(doc.selection));
  for (const record of records.all || []) {
    if (!record.isSuccess) {
      throw new Stop(
        "Couldn't export the selection as SVG: " + (record.errorMessage || 'unknown error') +
          '\n\nCheck that Affinity scripts may access files on your Desktop (Settings › Scripting).'
      );
    }
  }
  return name;
}

// --- settings ------------------------------------------------------------------

function askSettings() {
  const dialog = Dialog.create('FontHatch');
  const column = dialog.addColumn();

  const what = column.addGroup('Strokes');
  const mode = what.addComboBox('Mode', ['Hatch fill', 'Single-line font'], 0);
  const fill = what.addComboBox('Fill', FILL_LABELS, 0);
  const font = what.addComboBox('Single-line font', FONT_LABELS, 0);

  const sizes = column.addGroup('Sizes (mm)');
  const pen = sizes.addTextBox('Pen width', '0.3');
  const spacing = sizes.addTextBox('Spacing', '1.0');
  const angle = sizes.addTextBox('Angle (°)', '45');

  const outline = column.addGroup('Outline');
  const contour = outline.addCheckBox('Draw the outline', true);
  const separate = outline.addCheckBox('Outline on its own pen', false);

  const colours = column.addGroup('Colours (#rrggbb, empty = black)');
  const colour = colours.addTextBox('Fill pen', '');
  const contourColour = colours.addTextBox('Outline pen', '');

  const after = column.addGroup('Afterwards');
  const hide = after.addCheckBox('Hide the originals', true);

  const result = dialog.runModal();
  const ok = result === DialogResult.Ok || (result && result.value === DialogResult.Ok.value);
  if (!ok) return null;

  const number = (box, label) => {
    const value = parseFloat(String(box.text).replace(',', '.'));
    if (!isFinite(value)) throw new Stop(label + ' must be a number.');
    return value;
  };
  const hex = (box, label) => {
    const text = String(box.text || '').trim();
    if (!text) return null;
    if (!/^#?[0-9a-fA-F]{6}$/.test(text)) throw new Stop(label + ' must look like #1d2b64.');
    return text[0] === '#' ? text : '#' + text;
  };

  return {
    hide: !!hide.value,
    fonthatch: {
      mode: mode.selectedIndex === 1 ? 'singleline' : 'hatch',
      fill_type: FILLS[fill.selectedIndex] || 'spiraling',
      singleline_font: FONTS[font.selectedIndex] || 'futural',
      pen_width: number(pen, 'Pen width'),
      spacing: number(spacing, 'Spacing'),
      angle: number(angle, 'Angle'),
      draw_contour: !!contour.value,
      contour_separate_layer: !!separate.value,
      color: hex(colour, 'Fill pen colour'),
      contour_color: hex(contourColour, 'Outline pen colour'),
    },
  };
}

// --- drawing the strokes back --------------------------------------------------

function colourOf(hex) {
  if (!hex) return RGBA8(0, 0, 0);
  const n = parseInt(hex.slice(1), 16);
  return RGBA8((n >> 16) & 255, (n >> 8) & 255, n & 255);
}

function polyCurve(strokes, box) {
  const poly = PolyCurve.create();
  const at = (p) => [box.x + p[0] * box.width, box.y + p[1] * box.height];
  for (const stroke of strokes) {
    const last = stroke[stroke.length - 1];
    const closed = stroke.length > 2 && last[0] === stroke[0][0] && last[1] === stroke[0][1];
    const points = closed ? stroke.slice(0, -1) : stroke;
    const [x, y] = at(points[0]);
    const builder = CurveBuilder.create().beginXY(x, y);
    for (let i = 1; i < points.length; i++) {
      const [px, py] = at(points[i]);
      builder.lineToXY(px, py);
    }
    if (closed) builder.close();
    poly.addCurve(builder.createCurve());
  }
  return poly;
}

function hideOriginals(doc) {
  for (const attempt of [() => doc.hideSelection(doc.selection), () => doc.hideSelection()]) {
    try {
      attempt();
      return true;
    } catch (e) {
      /* try the next form */
    }
  }
  return false;
}

// --- main ------------------------------------------------------------------------

function main() {
  const doc = Document.current;
  if (!doc) throw new Stop('Open a document and select some text first.');
  const nodes = selectedNodes(doc);
  const box = selectionBox(nodes);

  const settings = askSettings();
  if (!settings) return;

  const dpi = doc.dpi || 72;
  const widthMm = (box.width / dpi) * 25.4;
  const file = exportSelection(doc);
  const answer = get('/hatch', {
    file: file,
    settings: JSON.stringify(settings.fonthatch),
    width_mm: widthMm.toFixed(4),
  });

  if (!answer.hatched.length && !answer.contour.length) {
    throw new Stop('FontHatch found no text or filled shapes in the selection.');
  }

  const hidden = settings.hide ? hideOriginals(doc) : false;

  const weight = answer.pen_width * box.width;
  const builder = AddChildNodesCommandBuilder.create();
  const pens = [
    [answer.hatched, answer.color],
    [answer.contour, answer.contour_color],
  ];
  let count = 0;
  for (const [strokes, hex] of pens) {
    if (!strokes.length) continue;
    const definition = PolyCurveNodeDefinition.create(
      polyCurve(strokes, box),
      null, // no fill: a pen only draws lines
      colourOf(hex),
      LineStyleDescriptor.createDefault(weight),
      null
    );
    builder.addPolyCurveNode(definition);
    count += strokes.length;
  }
  doc.executeCommand(builder.createCommand(true, NodeChildType.Main));

  console.log(
    'FontHatch: ' + count + ' strokes from ' + answer.glyphs + ' glyphs/shapes, page ' +
      answer.page_mm[0].toFixed(1) + ' × ' + answer.page_mm[1].toFixed(1) + ' mm' +
      (settings.hide && !hidden ? ' (originals could not be hidden: hide them yourself)' : '')
  );
  if (settings.hide && !hidden) {
    tell('Done. ' + count + " strokes added, but the originals couldn't be hidden: hide them yourself before plotting.");
  }
}

try {
  main();
} catch (e) {
  if (e instanceof Stop) tell(e.message);
  else {
    console.error(e && e.stack ? e.stack : String(e));
    tell('FontHatch hit an error: ' + (e && e.message ? e.message : String(e)) + '\n\nSee the Log Console for details.');
  }
}
