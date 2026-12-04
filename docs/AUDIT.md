# FontHatch audit — September 2026

Scope: every module in `src/fonthatch` (core pipeline, CLI, vpype plugin, vsketch GUI),
the test suite and the development setup, plus the new browser UI added alongside it.
Each finding below was reproduced before being fixed or reported; fixed ones have a
regression test in `tests/test_regressions.py` or `tests/test_web.py`.

## Fixed

| # | Severity | Finding | Where |
| --- | --- | --- | --- |
| 1 | High | **Filled shapes vanished in single-line mode.** `compose.py` hid every filled shape unconditionally, but SINGLELINE draws nothing for a shape, so a document (or a layer) rendered single-line lost its shapes from the output with nothing in their place. Shapes are now hidden only on layers rendered in HATCH mode (`compose.hide_replaced_originals`). | `core/compose.py`, `core/shapes.py` |
| 2 | High | **Centred / right-aligned multi-line text was misplaced.** `shape_block` anchored the whole `<text>` as one chunk using the *last* line's end, so every line except the last shifted by the last line's width (56px on the test file). Inkscape writes multi-line text exactly this way. Anchoring is now per SVG text chunk. Also fixed in passing: the shift used the run font's units-per-em for glyphs drawn from a fallback font. | `core/shaping.py` |
| 3 | High | **`<style>` stylesheets were ignored.** Illustrator's default export styles everything via classes. A `fill:none` frame was treated as unstyled (so filled): hatched solid and hidden. Text fell back to 16px sans-serif whatever its class said. Added a small stylesheet resolver (`core/css.py`: tag / class / id selectors, specificity, attribute < stylesheet < inline cascade). | `core/css.py`, `core/svg_text.py`, `core/shapes.py` |
| 4 | Medium | **Render cache ignored `guarantee_coverage`.** `_render_cache_key` omitted it, so toggling "guarantee coverage" in the GUI returned the stale cached fill. | `core/layers.py` |

## Found, not changed (recommendations)

| # | Severity | Finding | Suggestion |
| --- | --- | --- | --- |
| 5 | High (dev setup) | **The virtualenv tests a different copy of the project.** `.venv`'s editable install points at `/Users/tonino/PycharmProjects/PythonProject/FontHatch/src`, so `pytest` in this folder imports and tests *that* tree, not this one. | Run `.venv/bin/pip install -e ".[dev]"` from this folder (or add `pythonpath = ["src"]` under `[tool.pytest.ini_options]`). |
| 6 | Medium | **Library defaults are in px, the docs imply mm.** `HatchParams()` defaults to `pen_width=0.3` and `spacing=1.0` in CSS px (0.08mm and 0.26mm), while the CLI's `0.3mm`/`1mm` are converted. The README's Python example `pen_width=0.35` asks for a 0.09mm pen: 4× too dense, and very slow to hatch. | README example now uses `vpype.convert_length("0.35mm")`. Consider mm-based defaults, or documenting the unit on each field. |
| 7 | Medium | **Text features that silently misplace glyphs:** `letter-spacing`, `word-spacing`, `baseline-shift`, `textPath`, per-character `x`/`y` lists, and `<use>`-referenced text or shapes. All are common in Illustrator/Figma exports. | Support `letter-spacing` first (one extra advance per cluster in `_shape_run`); warn when the others are present. |
| 8 | Low | **Fixed curve flattening.** `_CURVE_STEPS = 8` segments per curve regardless of size, so large display type plots visibly faceted. | Flatten adaptively by chord tolerance, e.g. 0.05mm. |
| 9 | Low | Each run parses the SVG 3–4 times (text, shapes, compose, and vpype for `--occult`). | Parse once and pass the tree down. |
| 10 | Low | `pyproject.toml` says `0.1.0`; the last commit is titled 0.1.1. | Bump the version. |
| 11 | Info | The vsketch GUI (`gui/sketch.py`, ~1,500 lines) is mostly workarounds for vsketch limits: no conditional controls, fixed dropdowns, the double module load, cursor jumps, locale decimals. | Superseded by the browser UI below; keep it as a legacy entry point or retire it. |

## Checked and fine

- **XML external entities.** The installed lxml refuses external entities by default, so a
  crafted SVG can't read local files through the CLI. The web server also rejects them up
  front with a clear message.
- **Input overwrite guard.** It's consistently applied in the CLI, library and GUI export paths.
- **Hatch engine** (`core/hatch.py`). It's well reasoned and heavily documented, the coverage
  and threading logic is sound, and there are no correctness issues beyond #4.

## Browser UI (new)

`fonthatch-web`, or `python -m fonthatch.web`, is a local web app that replaces the vsketch viewer:

- **Standard library only.** It uses `http.server`, so there's nothing new to install and it
  works offline. It reuses `core` unchanged, and Export is byte-identical to the CLI (a test
  checks this).
- **Safety.** It binds to 127.0.0.1 and refuses non-loopback `Host` headers (DNS rebinding)
  and cross-origin writes. It serves a strict CSP, sanitises previews (no scripts or event
  handlers), bounds upload sizes, clamps every setting, and rejects external entities.
- **Speed.** Each open document keeps its outlines and a render cache, so after the first
  render a settings change only re-hatches the affected layers (tens of ms on the sample).
  Stale renders are cancelled on both sides.
- **UX.**
  - Per-layer overrides are picked from a list or by clicking the artwork.
  - Controls appear only when the chosen fill uses them.
  - The fill-type tiles and single-line font samples are drawn by the real engines.
  - Missing fonts are detected, and a font file can be added from the page.
  - Three preview modes: real pen width (Ink), stroke order and pen-up travel (Paths), and a
    time-accurate plot replay with a scrubber (Plot).
  - The status bar shows stroke count, drawn length, travel and estimated plot time, using
    editable machine speeds.
  - Also included: undo/redo, settings presets, drag and drop, keyboard shortcuts, light and
    dark themes, and a phone layout.

# Text fidelity audit — December 2026

Scope: does text land exactly where the file puts it, in the Text studio, the Plot studio
and the export? Method: 48 test texts covering what Illustrator, Affinity and Inkscape
write, laid out by FontHatch and by Chrome, compared letter by letter
(`getStartPositionOfChar`); combining accents were checked on the drawn outlines. Before:
29 of the 48 were misplaced, by up to 86px, and one of the three test files couldn't be read
at all. After: 46 match Chrome within 0.05px; the other two are listed under "Left as is".
Each fix has a test in `tests/test_fidelity.py`.

## Fixed

| # | Severity | Finding | Where |
| --- | --- | --- | --- |
| 1 | High | **Double spaces between words.** White space was collapsed per text node, not across the `<text>`: `Hello <tspan> world</tspan>` drew two spaces. Indented (pretty-printed) files gained stray spaces too. | `core/svg_text.py` |
| 2 | High | **Hand-kerned letters moved.** `x`/`y`/`dx`/`dy` lists (one value per letter, which is how Illustrator and Affinity write manual kerning) were read as their first value only, so every other letter was placed again by the font. Units in lists (`10px 20px`) are read now too. | `core/svg_text.py` |
| 3 | High | **Illustrator fonts fell back to DejaVu Sans.** `font-family:'ArialMT'` / `'Arial-BoldMT'` are PostScript names, not family names. Faces are now also found by PostScript and full name, both when drawing and when the font list says what's installed. | `core/font_resolve.py`, `web/session.py` |
| 4 | High | **`em` units made the whole file unreadable.** `dy="1.2em"` (Inkscape's line spacing) or `font-size="1.5em"` raised an error: "couldn't read the text in this SVG". `em`, `ex`, `rem`, `%`, `pt`, `mm`, size keywords, `larger`/`smaller` are now resolved like CSS. | `core/svg_text.py` |
| 5 | High | **Fonts set on a group were ignored.** Text properties inherited from `<svg>`/`<g>` (Affinity puts the font on the group) were dropped: the text fell back to 16px sans-serif. | `core/svg_text.py` |
| 6 | Medium | **Kerning and ligatures broke at every `<tspan>`.** Colouring one letter unkerned it from its neighbours ("AV" + red "AT"). Neighbouring runs set alike are now shaped together. | `core/shaping.py` |
| 7 | Medium | **Variable fonts drew Regular whatever the weight.** The weight asked for is now set on the font's `wght` axis, for the advances and the outlines. | `core/font_resolve.py`, `core/shaping.py`, `core/outlines.py` |
| 8 | Medium | **Accents built from combining marks sat too low.** HarfBuzz's mark offset points up; it was added to SVG's downward y. | `core/outlines.py`, `core/singleline.py` |
| 9 | Medium | **An empty `<tspan x y/>` moved the text after it**, and nested `dx`/`dy` were added together. Browsers do neither. | `core/svg_text.py` |
| 10 | Medium | **Not read:** `baseline-shift` (super/sub/lengths), `rotate`, `text-transform`, the `font` shorthand, `font-kerning`, `font-variant*` (small caps, synthesized when the font has none), `font-feature-settings`; tabs and newlines under `xml:space="preserve"` were drawn as glyphs. | `core/svg_text.py`, `core/shaping.py` |
| 11 | Low | **The preview inherited the page's typography.** The app's `font-variant-numeric: tabular-nums` changed digit widths in the drawn file. | `web/static/app.css` |
| 12 | Low | **Text studio split hand-kerned lines into one line per letter**, and lines spaced with `dy` didn't get their line spacing. Lines now start only where the baseline moves. | `core/text_edit.py`, `web/session.py` |

The Text studio's block fingerprint now hashes the characters only, so it no longer depends
on how the reader splits a text into runs. Edits saved in a project on a text with several
runs may be listed once as "changed in the SVG" when the project is reopened.

## Left as is

- **Chrome doesn't kern across a `<tspan>` when the SVG is scaled by its own size**
  (`width`/`height` ≠ `viewBox`), which is how the Plot studio zooms. So in the Plot studio,
  an *unhatched* original can lose a kerning pair at a `<tspan>` border (about 3px at 40px).
  FontHatch's layout, the hatching and the export keep the kerning, as the file opened in a
  browser and the design apps do. Zooming with a CSS transform instead would avoid it, but
  breaks every fixed-width stroke in the viewer (`vector-effect: non-scaling-stroke`).
- **Chrome on macOS draws Helvetica Neue at weight 300 with the Thin face**; FontHatch picks
  Light, the face that is weight 300. Files that name the face (`HelveticaNeue-Light`) are
  unaffected.
- Not supported: `textPath`, `textLength`, right-to-left and vertical text, `opsz`
  (optical size) on variable fonts.
- Synthesized small capitals are up to 0.8px from Chrome's at 24px (rounding of the 70%
  size).
- Editing a text whose letters are positioned one by one lays it out again (the studio says
  so). Two runs placed apart on one baseline (`WAVE` at x 0, `Toyota` at x 140) join up
  when edited.
