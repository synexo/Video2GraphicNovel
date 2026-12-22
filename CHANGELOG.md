# Changelog

## 1.0.0 (2026-12-22)

First open source release, built from the earlier single-file proof of concept.

### Added
* Installable package with `vgn` and `vgn-server` commands (`pip install .`).
* Folder libraries for the web app: `vgn-server --media FOLDER` works without Plex.
* `--no-subs` for caption-free picture books, `--title` for book metadata,
  `--frames-only` (used by the live reader).
* Built-in EPUB 3 writer (validated with epubcheck), replacing EbookLib.
* Test suite (unit, end-to-end and web app) and GitHub Actions CI.
* Three open example films with a download/build script and sample books.
* Docs: server guide, live-reader design, development guide.

### Changed
* Licensed MIT throughout. Dropping EbookLib (AGPL-3.0) keeps the project MIT.
* The live reader no longer composes pages or writes a PDF in the background; it
  only renders the panel frames it shows.
* Reader subtitle caches live in the output folder, not beside your videos.
* Frame grabs try a plain accurate input seek first (much faster per grab than the
  old fixed 5-second preroll on current ffmpeg).

### Fixed
* Subtitle auto-pick no longer chooses another language's SDH track when your
  language isn't present; it reports the choice instead.
* Subtitle files with doubled Windows line endings (`\r\r\n`) parse correctly.
* Temporary frame folders are removed reliably on Windows.
* `--start` keeps panel numbering global, so partial and resumed runs line up.
* Web page: titles and file names are shown as text, never as HTML.
* Web app: state-changing requests need a custom header (CSRF protection), and
  downloads are limited to PDF/EPUB files in a job's own folder.
