# FontHatch for Affinity

`FontHatch.js` is an Affinity script (Affinity by Canva 3.2 or later) that
turns the selected text into pen-plotter strokes without
leaving Affinity: hatch fill or a single-stroke font, drawn back into the
document as curves, ready to export for the plotter.

Only FontHatch's font-to-plotter step runs here. Its text editor stays in the
FontHatch app.

## How it works

Affinity scripts can't run Python, so FontHatch itself does the hatching:

1. The script exports the selection as an SVG into `~/Desktop/FontHatch/`. The
   Desktop is the only place Affinity scripts may write.
2. It asks FontHatch, running on this Mac at `localhost:8765`, to hatch that
   file with the same engine as the CLI.
3. FontHatch answers with the strokes. The script draws them over the
   selection as one curve per pen (the fill, plus the outline when it has its
   own pen), then hides the originals.

FontHatch deletes the temporary export once it has read it.

## Setup (once)

1. In Affinity, open **Settings › Scripting** and turn on **Enable Affinity
   Scripting**. Allow scripts to **access files on your Desktop** and to
   **access networks**. The script needs both: the first to export, the
   second to talk to FontHatch.
2. Add `FontHatch.js` to the **Scripts** panel (**Window › General ›
   Scripts**): open it in the Script Editor (**Window › Scripting**) and save
   it to the library, or ask Claude to save it there through Affinity's AI
   connector.

## Use

1. Start FontHatch: open **FontHatch.app**, or run `fonthatch-web --no-browser`.
   Either one listens on port 8765. The app takes that port when it's free.
2. In Affinity, select the text, then click **FontHatch**
   in the Scripts panel.
3. Pick the mode, fill, pen width, spacing, angle and colours. Sizes are in
   millimetres, as on the CLI.

The new curves land on top of the layer. Their line weight is the pen width,
so what you see is roughly what the pen draws.

## Limits

- **Beta APIs.** Affinity's scripting is in beta. The script was tested in
  Affinity 3.3 (French interface, 300 dpi document). If a step fails, the Log
  Console (**Window › Scripting**) shows the error.
- **Permissions.** The script checks both permissions before it starts and
  says which one is missing.
- **Placement.** Affinity's SVG export of a selection starts at the
  selection's base box. The strokes come back in the export's own units and
  are drawn from that same corner, so they land where the text was.
- **Scale.** The document's DPI tells FontHatch how big the text really is,
  so spacing and pen width come out in true millimetres. The Log Console line
  after each run gives the size FontHatch used.
- **Text only.** Filled shapes in the selection are left alone.
- **Undo.** Each run adds one or two curves and hides the text. Undo puts it
  back.
