# vgn-server: read and convert from your phone

A small LAN web app that runs **on the machine that holds your videos** (a Plex
server, a NAS, a desktop). From a phone's browser you search or browse the library
and then:

* **Read**: pages start appearing within seconds and you flip through the film as a
  comic, sized to your phone's screen. Nothing is downloaded. See [READER.md](READER.md).
* **Convert**: build a PDF (phone) or EPUB (Kindle) on the server and download it.

The video never leaves the server; only page images and finished files are sent.

## Install and run

```bash
pip install "video2graphicnovel[server]"     # Flask + waitress
pip install "video2graphicnovel[plex]"       # ... plus PlexAPI, for a Plex library
```

ffmpeg and ffprobe must be installed (see the main README).

**Folders (no Plex):**

```bash
vgn-server --media /srv/movies --media /srv/tv
```

Each folder becomes a library; every video file inside it (including subfolders) is
listed, with titles and years taken from the file names (`Sintel.2010.720p.mkv`
becomes "Sintel (2010)"). Put a text subtitle beside a video with the same base name
(`Sintel.2010.720p.en.srt`) or use files with embedded text subtitles.

**Plex:**

```bash
vgn-server
```

With no `--media` and no `media_folders` in the config, the server uses the Plex
Media Server on the same machine. It reads Plex's token by itself:

* Windows: the registry key `HKEY_CURRENT_USER\Software\Plex, Inc.\Plex Media Server`
  (value `PlexOnlineToken`). This is per-user, so run vgn-server **as the same Windows
  account that runs Plex**, or copy the value into `plex_token` in the config.
* Linux/macOS: Plex's `Preferences.xml`.
* Or, in Plex: Settings > Network > *List of IP addresses and networks allowed
  without auth*, add `127.0.0.1`.

On first run the server creates `vgn_server_config.json` in the current folder (or
the path given by `--config` or `$VGN_CONFIG`) with a random password, and prints:

```
  Login      : admin / 8Fk2p-Qz9wa
  Open on your phone:  http://<this-machine-ip>:8080
```

On your phone (same Wi-Fi), open that address and log in.

## Configuration (`vgn_server_config.json`)

| key | meaning |
|---|---|
| `library` | `auto` (default: folders if `media_folders` is set, else Plex), `plex` or `folders` |
| `media_folders` | list of folders, as paths or `{"path": ..., "title": ...}` |
| `plex_url` | Plex API base (default `http://localhost:32400`) |
| `plex_token` | leave blank to auto-read it |
| `username` / `password` | login for the web page (password generated on first run) |
| `output_dir` | where conversions and reader frames go (default `vgn_output` beside the config) |
| `keep` | keep the newest N finished conversions; older ones are deleted (default 3) |
| `host` / `port` | interface and port (default `0.0.0.0:8080`; see Security) |
| `ffmpeg_dir` | folder holding ffmpeg/ffprobe if they aren't on `PATH` |
| `hwaccel` | GPU decode: `none` (default), `auto`, `qsv`, `d3d11va`, `cuda`, `vaapi` |
| `workers` | parallel frame jobs (default 2) |
| `seek_timeout` | seconds allowed per frame grab (default 60) |
| `sub_lang` | preferred embedded subtitle language(s), for example `es,en` (default `en`) |
| `python_exe` | Python used to run conversions (default: the one running the server) |

`VGN_PLEX_URL`, `VGN_PLEX_TOKEN`, `VGN_USERNAME`, `VGN_PASSWORD` and `VGN_OUTPUT_DIR`
environment variables override the file. `--media`, `--host` and `--port` override it
for one run without changing the file.

ffmpeg is found on `PATH`, in `ffmpeg_dir`, in an `ffmpeg/bin` folder beside the
config, or in the usual winget, scoop, Chocolatey and Homebrew locations. The startup
log says which.

## Speed and GPU decoding

Frame grabbing is decode-bound, especially for HEVC/x265 files. With a capable GPU
(for example Intel Quick Sync on a NUC) set `hwaccel` to `qsv` or `d3d11va` on
Windows, `vaapi` on Linux, `cuda` on NVIDIA, or `auto`. If the accelerator fails on a
file, vgn falls back to software decoding. 8-bit and 10-bit sources both work.

Software HEVC decoding already uses every core, so a high `workers` count just
oversubscribes the CPU; 1 or 2 is usually fastest on a 4-core box.

Each conversion writes `vgn.log` (the full converter output) and `ffmpeg_grabs.log`
(every ffmpeg call with its wall time) into its output folder, which shows exactly
where time goes if a conversion is slow.

## Security

* The password uses **HTTP Basic auth, which is only safe over HTTPS**. On plain
  `http://` it travels base64-encoded (not encrypted) with every request. That's fine
  on a trusted home network and **not** fine on the internet. Before exposing the
  server, put it behind HTTPS (Caddy, nginx, a Cloudflare or Tailscale tunnel). Don't
  port-forward plain `http://`.
* The browser only ever sends library *keys*; file paths are resolved on the server,
  and conversions run with an argument list (no shell), so there is no path or
  command injection.
* Requests that change anything need a custom header that browsers only send for
  same-origin pages, which blocks cross-site request forgery.
* Downloads are limited to `.pdf`/`.epub` files inside a job's own folder.
* The server uses waitress when installed (the `[server]` extra), otherwise Flask's
  built-in server, which is fine for one household.
