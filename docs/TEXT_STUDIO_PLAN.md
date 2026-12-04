# Text studio — implementation plan

FontHatch gets two studios, switched from the top bar:

- **Text** — fix typos, restyle words, add and move text, set paragraph layout.
- **Plot** — today's app: hatching, pens, layers, preview, export.

## Decisions

| Question | Decision |
|---|---|
| Where edits live | In the `.fonthatch` project. The source SVG is never modified. **Save edited SVG as…** writes a new SVG if you want one. |
| Styling granularity | Per selection: any letters or words can be bold, italic, a different size, font or spacing. |
| Scope | Edit existing text, add new text blocks, drag blocks to move them. |
| Paragraph features (v1) | Line spacing, alignment (left / centre / right), word spacing, letter spacing, wrap to a width. |

## How it works

The rest of FontHatch (shaping, hatching, occlusion, layers, export) keeps reading plain SVG.
The Text studio doesn't change that pipeline: it **regenerates the edited `<text>` elements**
in a working copy of the SVG, and everything downstream runs on that copy.

```
original SVG ──► text model (blocks → lines → styled spans)
                     │  edits from the Text studio
                     ▼
               working SVG (edited <text>/<tspan>, explicit x/y per line)
                     │
                     ▼
        existing pipeline: outlines → hatch → preview / export
```

- **Text model**: each block keeps an anchor to its source `<text>` (document index +
  hash of its original text), its layer, position, paragraph settings and a list of
  styled spans. New blocks have no anchor and name the layer they belong to.
- **Line layout** (wrap, line spacing, alignment) is computed in Python with HarfBuzz —
  the same shaping the hatching uses — and written out as one `<tspan x y>` per line.
  So what you see in the Text studio is exactly where the pen will draw.
- **Unedited blocks are left byte-for-byte as they are** in the working SVG. Only a block
  you touch is rewritten.
- **The project file** gains a `text_edits` section (project version 1 → 2; version-1
  projects still open). If the source SVG changed since the edits were made, blocks whose
  anchor no longer matches are listed as conflicts instead of being applied blindly.

## Work, in order

### 1. Spacing support in the core (`core/svg_text.py`, `core/shaping.py`)
- Read `letter-spacing` and `word-spacing` (attributes, `style`, CSS), inherited like the
  other font properties; add them to `TextRun`.
- Apply them in `_shape_run` after each cluster / each space, including the
  fallback-font path.
- Tests in `test_svg_text.py` / `test_ligatures.py` (letter-spacing must not split ligatures'
  internal glyphs, only add space between clusters).

This also helps SVGs from Illustrator/Inkscape that already use tracking.

### 2. Text model and writer (new `core/text_edit.py`)
- `read_model(svg) → TextModel` from the existing parsed `TextBlock`s.
- `layout(block) → lines` — break on newlines and, when a width is set, at word boundaries
  using HarfBuzz advances; apply line height and alignment.
- `apply_model(svg_bytes, model) → svg_bytes` — replace edited `<text>` elements in place
  (keeping their transform and layer), insert new ones into their layer.
- Tests: round trip of every fixture unchanged; typo fix; bold word mid-line; wrap; alignment.

### 3. Session, server, project (`web/session.py`, `web/server.py`, `web/project.py`)
- `DocumentSession` keeps the original bytes and the edits; the working file is rebuilt on
  each edit and `reload()` runs as it does when a font is added.
- Endpoints: get the text model; put edits (debounced from the UI); measure/layout a block
  for live feedback; **Save edited SVG as…** (native dialog).
- Save/open `text_edits` in projects; conflict reporting on open.
- Edits go through the existing undo/redo stack.

### 4. Text studio UI (`static/index.html`, `app.js`, `app.css`)
- **Studio switch** in the top bar: `Text | Plot` (⌘1 / ⌘2).
- **Stage**: the server-rendered glyph outlines (true fonts, not browser fonts); click a
  block to select it, drag to move, a Text tool to click-and-type a new block, a handle to
  set the wrap width.
- **Right panel — editor**: a rich-text field for the selected block, with a toolbar:
  font family, weight (incl. **Bold**), *Italic*, size, letter spacing, word spacing;
  paragraph section: alignment, line spacing, wrap width, layer.
- Missing fonts are flagged as in the Plot studio; the font list offers installed families.
- Shortcuts: ⌘B, ⌘I, ⌘+/⌘− for size, Esc to leave editing.

### 5. Finish
- Packaging check of FontHatch.app (`packaging/macos`), README section, AUDIT notes.

## Known limits (v1)

- Text using per-character positioning (multi-value `x`/`y`, common in some Illustrator
  exports) or `textPath` is laid out normally once you edit it, so it can shift slightly.
  The studio will warn before the first edit of such a block.
- Vertical and right-to-left text stay out of scope, as today.
- Single-line (Hershey) fonts: spacing and layout work; bold/italic depend on what the
  single-line font offers.
