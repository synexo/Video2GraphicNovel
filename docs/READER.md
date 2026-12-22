# Live reading: how "Read" works

The web app's **Read** button starts flipping through a film as comic pages within
seconds, without building a PDF first. This page explains how.

## The key observation

The converter (`vgn`) is a batch pipeline:

1. `parse_srt` -> list of cues (start, end, text).
2. `build_plan(cues, ...)` -> list of panels: one or more per cue (a caption too tall
   for one panel is split over several frames), plus gap fillers so no two panels
   are more than `--interval` seconds apart. **This step is pure arithmetic; no video
   is touched.**
3. For every panel: decode the frame, style it, draw the caption, save a JPEG.
4. Tile the panels into pages and write the PDF/EPUB.

Step 3 is the expensive part, and a reader must not wait for all of it. But because
the plan is free, the reader knows the page count and every panel's timestamp and
text immediately. Only the pixels are missing.

## The design

```
browser                         server (vgn.server.reader)
-------                         --------------------------
POST /api/read/start  -------->  ReadSession
  {key, w, h, dpr, mode}           cues   = subtitles (sidecar .srt or embedded track)
                                   geometry from the viewport (fit_panels_portrait)
                                   plan   = build_plan(...)          # instant
                                   start `python -m vgn --frames-only --start T`
<------- {sid, pages, rows}          -> writes panel_00042.jpg ... into a per-movie folder
GET /api/read/<sid>/page/<n> --->  compose page n in memory from the panel files
<------- 200 image/jpeg            (or 202 + placeholder if not decoded yet)
```

* **Geometry comes from the browser.** The client sends `innerWidth`, `innerHeight`
  and `devicePixelRatio`. The server runs the same `fit_panels_portrait` the
  converter's phone preset uses, so a Read page and a converted page look alike.
  Device pixels are capped (1080x1920) with one aspect-preserving factor, which
  bounds decode cost without changing the number of rows.
* **One forward decode pass.** Rather than seeking for each frame, the reader starts
  the real converter with `--frames-only`, which decodes the film once from the
  starting point and writes each panel's frame as it goes. That is far cheaper per
  frame than seeking, so the pass quickly runs ahead of the reader.
* **Pages are composed on request** from the finished panel files (or, during the
  pass, from the raw decoded frames, which are styled and captioned on the spot and
  then kept). Composed pages go into a small LRU cache.
* **Jumps.** When the reader drags the slider far beyond the decoded range, the
  page request returns `202` straight away and the client shows a spinner. A
  supervisor thread waits for the cursor to settle (1 s), then restarts the pass a
  few pages before the target. Page requests themselves never restart anything, so
  a burst of requests can't cause a restart storm.
* **Reuse.** Panels are stored per movie and geometry (`read_<key>_<width>x<rows>`),
  so reopening a title, or flipping back, is instant. Folders for other titles are
  cleaned up when a session ends, and all of them when the server starts.
* **Rotation and resizing.** The client re-sends its viewport (debounced). If the
  quantized viewport changed, the server re-plans and the client jumps to the same
  fraction of the book.

## HTTP surface

All routes are behind the server's login.

```
POST /api/read/start            {key, w, h, dpr, mode}  -> {sid, pages, rows, title, mode}
GET  /api/read/<sid>/page/<n>                           -> image/jpeg (200 ready, 202 not yet)
POST /api/read/<sid>/viewport   {w, h, dpr}             -> {pages, rows, changed}
POST /api/read/<sid>/close                              -> {ok}
```

Sessions expire after 20 idle minutes.

## Edge cases

* **No text subtitles** (image-only PGS/VobSub, or none): Read reports it and
  suggests adding an `.srt` beside the video.
* **Subtitle extraction** happens once per video and is cached in the output folder
  (never in your media folders).
* **Landscape windows** get one or two tall panels per page; a true landscape layout
  is a possible future improvement.

## Ideas for later

* Remember the reading position per title.
* A landscape / two-page spread layout.
* WebP or AVIF pages for smaller payloads.
* Save a finished Read session as a PDF/EPUB without decoding again.
