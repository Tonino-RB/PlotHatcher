// FontHatch for Affinity — turn the selected text into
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
// that export's own units (Affinity's spread units, shifted to start at the
// selection's base box), and this script draws them back there as one curve
// per pen (fill, and contour when it's on a pen of its own).
'use strict';

const FONTHATCH_URL = 'http://localhost:8765/api/affinity';

const FILLS = ['spiraling', 'concentric', 'lines', 'crosshatch', 'zigzag', 'glyph_fill'];
const FILL_LABELS = ['Spiraling', 'Concentric', 'Lines', 'Crosshatch', 'Zigzag', 'Glyph fill'];
const FONTS = ['futural', 'futuram', 'rowmans', 'rowmand', 'timesr', 'scripts', 'cursive', 'gothiceng'];
const FONT_LABELS = ['Futura light', 'Futura medium', 'Roman simplex', 'Roman duplex', 'Times roman', 'Script', 'Cursive', 'Gothic English'];

const { Document, FileExportOptions, FileExportArea } = require('/document.js');
const { Application } = require('/application.js');
const { HttpRequest, RequestMethod } = require('/network.js');
const { Environment } = require('/environment.js');
const { Dialog, DialogResult } = require('/dialog.js');
const { CurveBuilder, PolyCurve } = require('/geometry.js');
const { PolyCurveNodeDefinition } = require('/nodes.js');
const { AddChildNodesCommandBuilder, NodeChildType } = require('/commands.js');
const { RGBA8 } = require('/colours.js');
const { FillDescriptor, BlendMode } = require('/fills.js');
const { LineStyleDescriptor } = require('/linestyle.js');
const { Selection } = require('/selections.js');
const { StoryDelta } = require('/storydelta.js');

class Stop extends Error {}

function tell(message) {
  if (typeof alert === 'function') alert(message);
  else Application.alert(message, 'FontHatch');
}

// --- talking to FontHatch ------------------------------------------------------

function checkPermissions() {
  const allowed = Environment.permissions;
  const missing = [];
  if (!allowed.fileSystem) missing.push('access files on your Desktop (to export the selection)');
  if (!allowed.network) missing.push('access networks (to reach FontHatch on this Mac)');
  if (missing.length) {
    throw new Stop(
      'FontHatch needs Affinity scripts to be allowed to:\n\n• ' + missing.join('\n• ') +
        '\n\nTurn these on in Affinity’s Settings (Model Context Protocol / Scripting), then run FontHatch again.'
    );
  }
}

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
  if (!list.length) throw new Stop('Select the text to turn into plotter strokes first.');
  return list;
}

// Characters selected inside one text box with the Text tool, as story
// ranges ([{begin, end}]), or null when whole objects are selected.
function selectedCharacters(doc, nodes) {
  if (nodes.length !== 1) return null;
  const ranges = [];
  for (const item of doc.selection.items) {
    for (const sub of item.subSelections) {
      if (Object.prototype.toString.call(sub) !== '[object TextSelection]' || sub.isEmpty) continue;
      for (const r of sub.ranges) {
        const begin = Math.min(r.begin, r.end), end = Math.max(r.begin, r.end);
        if (end > begin) ranges.push({ begin, end });
      }
    }
  }
  return ranges.length ? ranges : null;
}

// Story ranges -> FontHatch's "chars": the same ranges counted in non-space
// characters, which is how it matches them to the exported glyphs.
function inkRanges(text, ranges) {
  const inkBefore = (i) => text.slice(0, i).replace(/\s/g, '').length;
  return ranges.map((r) => inkBefore(r.begin) + '-' + inkBefore(r.end)).join(',');
}

function boxOf(node) {
  // A selection's SVG export is shifted so its *base* box (not the visible
  // one, which is wider for text) starts at the viewBox origin.
  const box = node.getSpreadBaseBox();
  if (!box) throw new Stop("Couldn't measure the selection.");
  return box;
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

function svgPreset() {
  // Preset names are localised ("SVG (pour exportation)" in French), so
  // they're found rather than spelled out. Affinity lists the general
  // export preset first; "flatten" would turn text into curves.
  const names = FileExportOptions.allPresetNames.filter((n) => /svg/i.test(n));
  if (!names.length) throw new Stop("Affinity has no SVG export preset, so the selection can't be exported.");
  return names.find((n) => /export/i.test(n)) || names[0];
}

function exportSelection(doc) {
  const name = 'affinity-' + Date.now() + '.svg';
  // FontHatch makes sure <Desktop>/FontHatch exists. Affinity's idea of the
  // Desktop is sent along: on Windows it is often inside OneDrive.
  const folder = get('/ping', { desktop: Application.userDesktopPath }).folder;
  const path = folder + (folder.indexOf('\\') >= 0 ? '\\' : '/') + name;
  const options = FileExportOptions.createWithPresetName(svgPreset());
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

function askSettings(hasCharacters) {
  const dialog = Dialog.create('FontHatch');
  const column = dialog.addColumn();

  let scope = null;
  if (hasCharacters) {
    scope = column.addGroup('Apply to').addComboBox('Apply to', ['Selected characters only', 'Whole text box'], 0);
  }

  const what = column.addGroup('Strokes');
  const mode = what.addComboBox('Mode', ['Hatch fill', 'Single-line font'], 0);
  const fill = what.addComboBox('Fill', FILL_LABELS, 0);
  const font = what.addComboBox('Single-line font', FONT_LABELS, 0);
  const round = what.addCheckBox('Round single-line corners', false);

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
    onlyCharacters: !!scope && scope.selectedIndex === 0,
    fonthatch: {
      mode: mode.selectedIndex === 1 ? 'singleline' : 'hatch',
      fill_type: FILLS[fill.selectedIndex] || 'spiraling',
      singleline_font: FONTS[font.selectedIndex] || 'futural',
      singleline_round_corners: !!round.value,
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

function penFill(hex) {
  const n = hex ? parseInt(hex.slice(1), 16) : 0;
  const colour = RGBA8((n >> 16) & 255, (n >> 8) & 255, n & 255);
  return FillDescriptor.createSolid(colour, BlendMode.Normal);
}

function polyCurve(strokes, box, viewbox) {
  const poly = PolyCurve.create();
  const at = (p) => [box.x + p[0] - viewbox[0], box.y + p[1] - viewbox[1]];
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

// Hides what was turned into strokes: the whole objects, or, for characters
// picked with the Text tool, just those characters (no fill, no stroke), so
// the rest of the text box stays as it was.
function hideOriginals(doc, nodes, onlyCharacters) {
  try {
    if (onlyCharacters) {
      const none = FillDescriptor.createNone();
      doc.formatText(StoryDelta.createComposite([StoryDelta.createBrushFill(none), StoryDelta.createPenFill(none)]));
    } else {
      doc.hideSelection(Selection.create(doc, nodes));
    }
    return true;
  } catch (e) {
    console.warn('FontHatch: could not hide the originals: ' + e);
    return false;
  }
}

// --- main ------------------------------------------------------------------------

function main() {
  checkPermissions();
  const doc = Document.current;
  if (!doc) throw new Stop('Open a document and select some text first.');
  const nodes = selectedNodes(doc);
  const box = selectionBox(nodes);
  const characters = selectedCharacters(doc, nodes);

  const settings = askSettings(!!characters);
  if (!settings) return;

  // Either way Affinity exports the whole text box; FontHatch keeps only
  // the selected characters' strokes when asked to.
  const file = exportSelection(doc);
  const query = {
    file: file,
    settings: JSON.stringify(settings.fonthatch),
    dpi: String(doc.dpi),
    desktop: Application.userDesktopPath,
  };
  if (settings.onlyCharacters) query.chars = inkRanges(String(nodes[0].text), characters);
  const answer = get('/hatch', query);

  if (!answer.hatched.length && !answer.contour.length) {
    throw new Stop('FontHatch found no text in the selection.');
  }

  const hidden = settings.hide ? hideOriginals(doc, nodes, settings.onlyCharacters) : false;

  const weight = answer.pen_width; // already in spread units
  const builder = AddChildNodesCommandBuilder.create();
  const pens = [
    [answer.hatched, answer.color],
    [answer.contour, answer.contour_color],
  ];
  let count = 0;
  for (const [strokes, hex] of pens) {
    if (!strokes.length) continue;
    const definition = PolyCurveNodeDefinition.create(
      polyCurve(strokes, box, answer.viewbox),
      FillDescriptor.createNone(), // a pen only draws lines
      penFill(hex),
      LineStyleDescriptor.createDefault(weight),
      null
    );
    builder.addPolyCurveNode(definition);
    count += strokes.length;
  }
  doc.executeCommand(builder.createCommand(true, NodeChildType.Main));

  console.log(
    'FontHatch: ' + count + ' strokes from ' + answer.glyphs + ' glyphs, page ' +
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
