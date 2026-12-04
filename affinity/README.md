# FontHatch for Affinity

`FontHatch.js` is an Affinity script (Affinity by Canva 3.2 or later) that
turns the selected text into pen-plotter strokes without leaving Affinity:
hatch fill or a single-stroke font, drawn back into the document as curves,
ready to export for the plotter.

Only FontHatch's font-to-plotter step runs here. Its text editor stays in the
FontHatch app.

## What it needs

- **Affinity by Canva 3.2 or later**, on macOS or Windows, with scripting
  turned on. Scripts must be allowed to **access files on your Desktop** (to
  export the selection) and to **access networks** (to reach FontHatch on
  the same computer). Both are in Affinity's Settings (Scripting, and on some
  versions Model Context Protocol).
- **FontHatch running on the same computer**, on port 8765. Affinity
  scripts can't run Python, so FontHatch does the hatching. This means one of:
  - the background FontHatch the installer below sets up (macOS or Windows);
  - FontHatch.app (macOS);
  - `fonthatch-web --no-browser` from a Python install of FontHatch.

  Nothing leaves the computer: the script only talks to `localhost`.
- To install FontHatch itself: **Python 3.10 or newer**
  ([python.org](https://www.python.org/downloads/)) and an internet
  connection for the download (about 280 MB once installed).

## Install

The installers set everything up inside your own account. They need no
administrator rights. Each one explains what it's about to do and asks a few
questions; press Return to keep the suggested answer:

- start FontHatch automatically at login, or not;
- which port FontHatch uses (8765 unless another program has it; the copy
  of the script is updated to match);
- whether to also put `FontHatch.js` on the Desktop.

At the end each installer prints a step-by-step guide for Affinity, with
troubleshooting, and saves it as `HOW-TO.txt` next to FontHatch.

**macOS**: in Terminal, from a downloaded copy of this project:

```bash
bash affinity/install/install-mac.sh
```

or straight from GitHub:

```bash
curl -fsSL https://raw.githubusercontent.com/Tonino-RB/PlotHatcher/master/affinity/install/install-mac.sh | bash
```

Options: `--yes` takes every default without asking, `--no-background`
doesn't start FontHatch at login, and `--port N` picks the port. When piping,
pass them as `... | bash -s -- --yes`.

**Windows**: in PowerShell, from a downloaded copy of this project:

```powershell
powershell -ExecutionPolicy Bypass -File affinity\install\install-windows.ps1
```

or straight from GitHub:

```powershell
irm https://raw.githubusercontent.com/Tonino-RB/PlotHatcher/master/affinity/install/install-windows.ps1 | iex
```

Options: `-Yes`, `-NoBackground` and `-Port N` after the `-File` form. When
piping through `iex`, set `$env:FONTHATCH_YES`, `$env:FONTHATCH_NO_BACKGROUND`
or `$env:FONTHATCH_PORT` first.

Each installer:

1. finds Python 3.10+;
2. makes FontHatch its own Python environment (macOS:
   `~/Library/Application Support/FontHatch/affinity`, Windows:
   `%LOCALAPPDATA%\FontHatch\affinity`) and installs the engine into it,
   without the legacy vsketch GUI and its Qt libraries;
3. if you want, starts FontHatch in the background now and at every login
   (macOS: a LaunchAgent, Windows: a shortcut in the Startup folder);
4. puts `FontHatch.js` on the clipboard;
5. writes the guide, `HOW-TO.txt`.

Then, in Affinity: **Window › Scripting › Script Editor**, make a new
script, paste, and save it to the library as **FontHatch**. It shows up in
**Window › General › Scripts**.

To remove it: `affinity/install/uninstall-mac.sh` or
`affinity\install\uninstall-windows.ps1`. Delete the script from Affinity's
Scripts panel yourself.

The installers install from GitHub's `master` branch unless they're run from
a copy of the project. Set `FONTHATCH_REF` to a branch or tag to pick
another.

## Use

1. In Affinity, select the text:
   - a whole **text box** (or several) with the Move tool, or
   - **some characters** inside a text box with the Text tool.
2. Click **FontHatch** in the Scripts panel.
3. Choose:
   - **Apply to** (only when characters are selected): the selected
     characters only, or the whole text box;
   - mode (hatch fill or single-line font), fill, single-line font and
     **Round single-line corners**;
   - pen width, spacing and angle, in millimetres;
   - outline, and colours.

The strokes are drawn as one curve per pen, with the pen width as line
weight, on top of the layer. Then the originals are hidden:

- **whole text box:** the text box is hidden;
- **selected characters:** only those characters lose their fill, and the
  rest of the box stays as it was. That lets you hatch parts of one text box
  with different settings.

## How it works

1. The script exports the selection as an SVG into `<Desktop>/FontHatch/`.
   The Desktop is the only place Affinity scripts may write. For selected
   characters the export is the whole text box.
2. It asks FontHatch at `localhost:8765` to hatch that file with the same
   engine as the CLI, at the document's DPI so millimetres come out right. For
   selected characters it also says which ones, counted without spaces.
3. FontHatch answers with the strokes, in the export's own units, and deletes
   the temporary export.

## Limits

- **Beta APIs.** Affinity's scripting is in beta. The script was tested in
  Affinity 3.3 on macOS (French interface, 300 dpi document). The Windows
  installer hasn't been run on Windows yet. If a step fails, the Log Console
  (**Window › Scripting**) shows the error.
- **Permissions.** The script checks both permissions before it starts and
  says which one is missing.
- **Text only.** Filled shapes in the selection are left alone.
- **Selected characters** are matched to the export by counting non-space
  characters. Text that Affinity adds on its own when it lays out the box
  (automatic hyphens, for example) would shift the count.
- **Undo.** Each run adds one or two curves and hides the originals. Undo
  (two or three steps) puts things back.
