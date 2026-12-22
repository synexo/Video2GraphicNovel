# Video2GraphicNovel

Turn a video and its subtitles into a **graphic novel**: a searchable PDF or a
fixed-layout EPUB with one captioned frame per line of dialogue, laid out to fit a
phone, a Kindle, or any screen you name. Or skip the file and **read a film live**,
page by page, in your phone's browser.

| Tears of Steel (phone) | Sintel (phone) | Night of the Living Dead (phone) |
|:---:|:---:|:---:|
| ![Tears of Steel](examples/samples/tears_of_steel_preview.jpg) | ![Sintel](examples/samples/sintel_preview.jpg) | ![Night of the Living Dead](examples/samples/night_of_the_living_dead_preview.jpg) |
| CC BY 3.0, Blender Foundation | CC BY 3.0, Blender Foundation | Public domain |

The sample books behind these previews are in [`examples/samples/`](examples/samples/);
[`examples/`](examples/) has the script that downloads the films and rebuilds them.

## What it does

* **One panel per subtitle cue.** A frame is grabbed shortly after each cue starts and
  the line is drawn on as a caption. SDH cues such as `[door creaks]` are kept.
* **Nothing skipped.** Quiet stretches get a frame every few seconds, and a caption
  too long for one panel is spread over several frames from the same moment.
* **Fits your screen.** Presets for phones and Kindles, or `--device custom,W,H` for
  any portrait screen; the number of panels per page follows the film's aspect ratio.
* **Searchable and accessible.** PDFs carry an invisible text layer (search, select,
  text-to-speech). EPUBs carry the dialogue as image alt text for screen readers.
* **Comic looks.** Optional `posterize`, `ink` and `halftone` styles, and an e-ink
  tuned grayscale.
* **Finds the subtitles for you.** Uses a sidecar `.srt`, or extracts an embedded text
  track (SRT, ASS/SSA, WebVTT, mov_text), preferring your language and SDH.
* **Fast.** Frames come from a single decode pass over the film, with optional GPU
  decoding (`--hwaccel`). A feature film usually takes a few minutes on a laptop.
* **A web app for your media server.** `vgn-server` lists a Plex library or plain
  folders, converts on the server, and can stream a film as comic pages to a phone.

## Install

You need **Python 3.10+** and **ffmpeg** (with `ffprobe`) on your `PATH`.

```bash
pip install "git+https://github.com/synexo/Video2GraphicNovel"
# or, from a clone:
pip install .
```

Optional extras: `[gui]` (a desktop form via Gooey), `[server]` (the web app),
`[plex]` (the web app plus Plex support), `[dev]` (tests).

ffmpeg: `winget install Gyan.FFmpeg` on Windows, `brew install ffmpeg` on macOS,
`sudo apt install ffmpeg` on Debian/Ubuntu.

## Quick start

```bash
# Phone: colour PDF, panels sized for a 1080x2400 screen
vgn --video Movie.mkv --device phone

# Kindle: grayscale fixed-layout EPUB (send it with Send-to-Kindle)
vgn --video Episode.mkv --device kindle

# Any portrait screen, both formats, an external subtitle file and a title
vgn --video Movie.mp4 --subtitles Movie.en.srt --device custom,1170,2532 \
    --format both --title "My Movie" -o my_movie

# Comic look: halftone frames on a 2x3 grid
vgn --video Movie.mkv --style halftone --cols 2 --rows 3

# Which subtitle tracks are inside the file?
vgn --video Movie.mkv --list-subs
vgn --video Movie.mkv --sub-lang es --device phone       # pick Spanish

# No subtitles at all? Make a picture book with a frame every 4 seconds
vgn --video Silent.mp4 --no-subs --interval 4 --device phone

# Try a few minutes first
vgn --video Movie.mkv --device phone --start 600 --end 900
```

Run `vgn` with no arguments to open the GUI (needs the `[gui]` extra). `vgn --help`
lists every option; presets only fill in options you didn't set, so any flag can
override them. Output goes next to the video by default (`Movie.mkv` -> `Movie.pdf`).

### Useful options

| Option | What it does |
|---|---|
| `--device phone \| kindle \| custom,W,H` | One-shot preset for the target screen |
| `--format pdf \| epub \| both` | Output format (phone: PDF, Kindle: EPUB) |
| `--subtitles FILE`, `--sub-lang en,es`, `--sub-stream N` | Choose the dialogue source |
| `--offset 1.5` | Seconds after a cue starts to grab its frame |
| `--interval 5` | Longest gap between panels in quiet stretches |
| `--style none \| posterize \| ink \| halftone \| grey` | Frame look |
| `--caption-bg bar \| outline \| none`, `--font`, `--font-scale` | Caption look |
| `--cols`, `--rows`, `--gutter`, `--bg` | Page grid |
| `--force-source-aspect 16:9` | Crop letterboxed or odd-shaped sources |
| `--max-filesize 50` | Split into volumes of at most 50 MB |
| `--hwaccel auto \| qsv \| cuda \| vaapi \| d3d11va` | GPU decoding |
| `--title`, `--no-text-layer`, `--keep-subs`, `--keep-frames`, `--resume` | Extras |

## The web app

`vgn-server` is a small LAN web app meant to run on the machine that holds your
videos. From your phone's browser you search or browse the library, then either
**Convert** a title to PDF/EPUB and download it, or **Read** it straight away: pages
appear within seconds while the film is decoded in the background.

```bash
pip install "video2graphicnovel[server]"          # add [plex] for Plex support
vgn-server --media ~/Videos                        # plain folders, no Plex needed
vgn-server                                         # a Plex server on this machine
```

The first run writes `vgn_server_config.json` with a random password and prints the
login. Every page is behind that password, but it is plain HTTP Basic auth: keep it
on your home network or put it behind HTTPS. See [docs/SERVER.md](docs/SERVER.md) for
setup, configuration and security, and [docs/READER.md](docs/READER.md) for how live
reading works.

## Examples

[`examples/`](examples/) holds three films that anyone may use:

| Film | License | Subtitles |
|---|---|---|
| Night of the Living Dead (1968) | Public domain | Our own Whisper transcript, CC0 ([file](examples/subtitles/night_of_the_living_dead.en.srt)) |
| Sintel (2010) | CC BY 3.0, Blender Foundation | Embedded in the official release (shows auto-extraction) |
| Tears of Steel (2012) | CC BY 3.0, Blender Foundation | Official `.srt` from the Blender Foundation |

```bash
python examples/examples.py fetch      # download and checksum the films (about 1.6 GB)
python examples/examples.py build      # full phone, Kindle and comic-style books
python examples/examples.py samples    # the short excerpts kept in examples/samples/
```

For scale: on a 4-core machine, the full 96-minute Night of the Living Dead (720p
H.264, 1,054 subtitle lines) became a phone PDF and EPUB in about two minutes.

## Limitations

* Image-based subtitles (PGS, VobSub) need OCR, which vgn doesn't do. Supply a text
  `.srt` instead (`--subtitles`, or a matching `.srt` beside the video).
* Pages are portrait; landscape screens are not a target yet.
* EPUB search depends on the reader app (the text is in alt text). The PDF is the
  format to choose for full-text search.
* One video per run; use a shell loop for a series.

## Development

```bash
pip install -e ".[dev,server]"
pytest
```

[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) explains the pipeline and the design
choices; [CONTRIBUTING.md](CONTRIBUTING.md) has the ground rules.

## License

The code is under the [MIT License](LICENSE). It uses Pillow (MIT-CMU), ReportLab
(BSD), pikepdf (MPL-2.0) and, optionally, Flask and PlexAPI (BSD), waitress (ZPL)
and Gooey (MIT); ffmpeg is run as a separate program. vgn writes EPUB files itself
rather than using an AGPL-licensed EPUB library, so the whole project stays MIT.

The example films, their frames and the sample books keep their own licenses, listed
in [examples/README.md](examples/README.md). Tears of Steel and Sintel are
(CC) Blender Foundation, CC BY 3.0 (mango.blender.org, www.sintel.org).
