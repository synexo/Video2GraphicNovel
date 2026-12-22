# Development guide

How the code is laid out and why. User-facing docs are the [README](../README.md),
[SERVER.md](SERVER.md) and [READER.md](READER.md).

## Layout

```
src/vgn/
  core.py          the whole conversion pipeline and the `vgn` CLI/GUI
  epub.py          a tiny dependency-free EPUB 3 writer for image books
  server/
    app.py         `vgn-server`: Flask routes, config, conversion jobs
    library.py     where videos come from: PlexLibrary and FolderLibrary
    reader.py      live page-by-page reading sessions
    page.html      the single-page web UI (vanilla JS, no build step)
tests/             pytest; end-to-end tests make a synthetic clip with ffmpeg
examples/          example films catalog, download/build script, samples
```

## Dependencies

* Runtime: **Pillow, reportlab, pikepdf**. pikepdf only adds lossless compression to
  PDF images; its import is guarded, so the PDF still works without it.
* System: **ffmpeg and ffprobe** on `PATH`. They run as separate programs.
* Optional: **Gooey** (GUI, imported lazily), **Flask + waitress** (web app),
  **PlexAPI** (Plex library).
* EPUBs are written by `vgn/epub.py`. The project used to depend on EbookLib, which
  is AGPL-3.0; writing the handful of files an image EPUB needs keeps the whole
  project MIT. The output validates cleanly with epubcheck.
* Python 3.10+. `argparse.BooleanOptionalAction` is avoided on purpose because older
  Gooey versions choke on it (see `--no-text-layer`).

## The pipeline

`core.run(args)` runs these stages in order:

1. **Subtitles**: `--subtitles`, else auto-extract an embedded text track
   (`probe_subtitle_streams` -> `select_subtitle_stream` -> `extract_subtitle`), or
   none with `--no-subs`.
2. **Device and geometry**: parse `--device` (kindle | phone | custom,W,H), then work
   out rows, frame width and gutters, plus the style, format and quality options.
3. **Plan**: `build_plan(cues, duration, offset, interval, font, frame_w, frame_h)`
   -> list of `Panel(time, text, index)`. Splits overflowing captions and adds gap
   fillers. It needs the font and frame size, so those are resolved first.
4. **Frames**: `produce_frames_batched` decodes the film once with an ffmpeg
   `select=eq(n,...)` filter for constant-frame-rate sources; otherwise
   `produce_frames` grabs each frame with a fast input seek (`grab_frame`, with
   fallbacks and a timeout). Each frame then goes through `apply_style` and
   `draw_caption` and is saved as a JPEG. Failures are logged, never fatal.
   `--frames-only` stops here (the live reader uses this).
5. **Pages**: `compose_pages` tiles frames into a `cols x rows` grid and records
   where each caption sits. A 1x1 layout passes frames through untouched.
6. **Volumes**: `split_into_volumes` packs pages under `--max-filesize`.
7. **Books**: `build_pdf` and/or `build_epub` per volume.

`build_parser(gui=False)` is the single source of argument definitions; with
`gui=True` it builds a GooeyParser with file-picker widgets. `entry()` launches the
GUI when there are no arguments.

## Key functions

* `parse_srt` / `clean_cue_text`: strips `<...>` and `{...}` tags, keeps SDH
  `[...]`/`(...)` cues, and flattens authored line breaks (honouring them gave ragged
  lines at large font sizes).
* `wrap_lines(text, font, max_w)`: wraps in displayed-line units, breaking a single
  over-wide token at character level only as a last resort.
* `build_plan`: one panel per cue at `start + offset` (moved to the cue's midpoint
  when the offset overshoots a short cue). A caption that needs more lines than a
  panel holds (`_caption_capacity`) is split into N chunks shown on frames taken at
  the midpoints of N equal slices of the cue. Then gap fillers every `interval`
  seconds. Panel indices are assigned after sorting and stay global even with
  `--start` (the reader relies on this).
* `select_subtitle_stream`: preferred language first (2/3-letter aliases), SDH ranked
  ahead, forced tracks avoided, then `und`, then a lone track. A track in another
  language never qualifies just for being SDH.
* `apply_style`: Pillow-only `posterize`, `ink`, `halftone` and e-ink `grey`
  (autocontrast and an optional gamma lift).
* `grab_frame`: accurate input seek first (cheap on modern ffmpeg), a short preroll
  hybrid as fallback, an output seek near the start as a last resort; optional
  hardware decoding that disables itself after repeated failures.

## Device model

* **kindle**: grayscale, fixed-layout EPUB, sized for a Paperwhite (1072x1448) with
  the *anchor* sizing (`preset.rows * aspect * 9/16` rows).
* **phone**: colour PDF, sized for 1080x2400 with `fit_panels_portrait`.
* **custom,W,H**: portrait only, `fit_panels_portrait`.
* `fit_panels_portrait` fills the screen width, stacks as many guttered panels as fit
  the height, then grows the vertical gutter (up to 2x) to absorb the slack. The
  panel count follows the source aspect ratio, never its resolution.
* The gutter floor is 1.5% of the device's short edge; `--gutter` raises it.
* Presets only fill options the user didn't set.

## Text layers

* **PDF**: real invisible text (`setTextRenderMode(3)`) over each caption band, in an
  embedded Unicode TTF so non-Latin captions extract. Searchable, selectable, works
  with text-to-speech.
* **EPUB**: the caption goes in each image's `alt` text. CSS-hidden body text is
  unreliable (many readers force colours or ignore positioning, so it shows), so it
  isn't used. In-book search over alt text depends on the reader.

## PDF and EPUB details

* `build_pdf` turns off reportlab's ASCII85 image encoding (about 25% smaller),
  deflates page content, and then wraps each JPEG stream in an extra lossless
  FlateDecode with pikepdf (another 5-16%).
* `vgn/epub.py` writes EPUB 3 with an EPUB 2 NCX table of contents, a `mimetype`
  entry stored first, `rendition:layout pre-paginated` for fixed layout, a per-page
  viewport, and Kindle's `original-resolution` hint.

## The web app

* `app.configure()` loads the config, picks the library backend
  (`library.make_library`) and starts the reader. Routes use module globals, which
  keeps the single-process app simple; tests call `configure()` with a temp config.
* Conversions run `python -m vgn ...` as a subprocess in a new process group, so a
  cancel kills ffmpeg children too. Progress is parsed from the `frames: N/M` lines.
* The reader runs the same converter with `--frames-only`; see READER.md.
* The browser sends keys, never paths. POSTs need the `X-VGN-Request: 1` header
  (CSRF guard). The page builds every bit of user-visible text with `textContent`.

## Testing

```bash
pip install -e ".[dev,server]"
pytest
```

The suite makes a 30-second `testsrc2` clip with ffmpeg and runs the real CLI and the
Flask app on it (those tests are skipped when ffmpeg is missing). Useful extra checks:

* `epubcheck book.epub` (`pip install epubcheck`, needs Java) validates EPUBs.
* `pypdf` extracts the PDF text layer; `pikepdf` shows image filters.
* For the GUI parser without a display, stub `gooey` with a `GooeyParser` subclass of
  `ArgumentParser` that drops `widget`/`gooey_options`, and call `build_parser(gui=True)`.

## Known limitations

* EPUB search is weak (alt text only); PDF is the searchable format.
* Landscape targets are unsupported (custom devices must be portrait).
* Anamorphic sources: the display aspect is used for layout, but frames are grabbed
  at the coded size, so non-square-pixel sources can look stretched.
* No MOBI (Send-to-Kindle takes EPUB).
* One video per run.

## Conventions

* Prose comments, lines around 90 characters, few dependencies, optional libraries
  imported lazily.
* Keep `--help`, the README and this file accurate when options change.
* Every source file carries an `SPDX-License-Identifier: MIT` line.
