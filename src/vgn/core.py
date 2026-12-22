"""
vgn.core — the Video-to-Graphic-Novel pipeline.

Turn a video + subtitle (.srt) file into a PDF / EPUB "graphic novel":
  * one frame captured per subtitle entry (a configurable moment after the cue starts),
    with the subtitle text overlaid as a caption, and
  * additional "gap-filler" frames during long stretches with no subtitles, so you
    never go more than --interval seconds without a panel.

The only system dependency is a working ffmpeg/ffprobe on PATH.

Run `vgn` (or `python -m vgn`) with no arguments to launch the optional GUI; pass any
argument to run on the command line.

Example:
  vgn --video movie.mkv --device phone
  vgn --video movie.mkv --subtitles movie.en.sdh.srt --format both -o my_novel

SPDX-License-Identifier: MIT
"""

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from glob import glob
from dataclasses import dataclass
from typing import List, Optional, Tuple

from . import __version__
from PIL import (Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter,
                 ImageFont, ImageOps)


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Cue:
    start: float          # seconds
    end: float            # seconds
    text: str


@dataclass
class Panel:
    time: float           # capture timestamp in seconds
    text: Optional[str]   # caption to overlay (None => gap-filler frame)
    index: int = 0        # fill-in order after sorting


# --------------------------------------------------------------------------- #
# Subtitle parsing
# --------------------------------------------------------------------------- #
_TS_RE = re.compile(
    r"(\d+):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d+):(\d{2}):(\d{2})[,.](\d{1,3})"
)
_TAG_RE = re.compile(r"<[^>]+>")          # HTML-ish tags: <i>, <b>, <font ...>
_ASS_RE = re.compile(r"\{[^}]*\}")        # ASS override tags: {\an8}, {\i1} ...


def _ts_to_seconds(h, m, s, ms) -> float:
    ms = ms.ljust(3, "0")  # "5" -> "500"
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def clean_cue_text(raw: str) -> str:
    """Strip styling tags but KEEP SDH bracket/paren cues like [door creaks].
    Authored line breaks are flattened to spaces and the text is width-wrapped
    later — at larger caption fonts, honouring authored breaks made ragged lines."""
    raw = _TAG_RE.sub("", raw)
    raw = _ASS_RE.sub("", raw)
    lines = [ln.strip() for ln in raw.splitlines()]
    lines = [ln for ln in lines if ln]
    text = " ".join(lines)
    return re.sub(r"\s+", " ", text).strip()


def parse_srt(path: str) -> List[Cue]:
    # newline="" reads line endings raw, so they can be normalised here, including
    # the "\r\r\n" of files converted to Windows line endings twice.
    with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        content = fh.read()
    content = content.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n\s*\n", content)  # blocks are separated by blank lines
    cues: List[Cue] = []
    for block in blocks:
        m = _TS_RE.search(block)
        if not m:
            continue
        start = _ts_to_seconds(*m.group(1, 2, 3, 4))
        end = _ts_to_seconds(*m.group(5, 6, 7, 8))
        # Everything after the timestamp line is the text.
        text_part = block[m.end():].strip("\n")
        text = clean_cue_text(text_part)
        if text and end > start:
            cues.append(Cue(start=start, end=end, text=text))
    cues.sort(key=lambda c: c.start)
    return cues


# --------------------------------------------------------------------------- #
# ffprobe / ffmpeg helpers
# --------------------------------------------------------------------------- #
def probe_duration(video: str) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", video],
        capture_output=True, text=True,
    )
    try:
        return float(out.stdout.strip())
    except ValueError:
        raise SystemExit(f"Could not read duration from {video!r}:\n{out.stderr}")


def probe_video_info(video: str) -> Tuple[float, int, int]:
    """Return (aspect, coded_width, coded_height). aspect honours anamorphic DAR;
    the coded dimensions are what a center-crop is computed against."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,display_aspect_ratio",
         "-of", "json", video],
        capture_output=True, text=True,
    )
    try:
        st = json.loads(out.stdout or "{}").get("streams", [{}])[0]
    except (json.JSONDecodeError, IndexError):
        return 16 / 9, 1920, 1080
    w = int(st.get("width") or 0)
    h = int(st.get("height") or 0)
    aspect = (w / h) if (w and h) else 16 / 9
    dar = st.get("display_aspect_ratio")
    if dar and ":" in dar:                       # e.g. "12:5" for 2.40:1
        a, b = dar.split(":")
        try:
            a, b = float(a), float(b)
            if a > 0 and b > 0:
                aspect = a / b
        except ValueError:
            pass
    return aspect, (w or 1920), (h or 1080)


def probe_pix_fmt(video: str) -> str:
    """Source pixel format (e.g. yuv420p, yuv420p10le); '' if unknown."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=pix_fmt", "-of", "default=nw=1:nk=1", video],
        capture_output=True, text=True,
    )
    return (out.stdout or "").strip()


def probe_fps(video: str) -> Tuple[float, bool]:
    """Return (fps, is_cfr). Batched extraction maps timestamps to frame numbers,
    which is only reliable for constant-frame-rate video, so we detect CFR by
    comparing average and base frame rates."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=avg_frame_rate,r_frame_rate", "-of", "json", video],
        capture_output=True, text=True,
    )

    def rate(s):
        try:
            a, b = str(s).split("/")
            a, b = float(a), float(b)
            return a / b if b else 0.0
        except (ValueError, ZeroDivisionError):
            return 0.0

    try:
        st = json.loads(out.stdout or "{}")["streams"][0]
    except (json.JSONDecodeError, KeyError, IndexError):
        return 0.0, False
    avg = rate(st.get("avg_frame_rate", "0/0"))
    r = rate(st.get("r_frame_rate", "0/0"))
    if avg <= 0:
        avg = r
    cfr = avg > 0 and r > 0 and abs(avg - r) / max(avg, r) < 0.01
    return avg, cfr


def parse_aspect(s: str) -> float:
    """Parse an aspect given as 'W:H' (e.g. '16:9') or a decimal (e.g. '2.39')."""
    s = str(s).strip()
    try:
        if ":" in s:
            a, b = s.split(":", 1)
            a, b = float(a), float(b)
            if a > 0 and b > 0:
                return a / b
        else:
            v = float(s)
            if v > 0:
                return v
    except ValueError:
        pass
    raise SystemExit(f"--force-source-aspect: invalid value {s!r} "
                     "(use W:H like 16:9, or a decimal like 2.39)")


def center_crop_dims(src_w: int, src_h: int, target_aspect: float) -> Tuple[int, int]:
    """Largest centered even-sized crop of src with the target aspect."""
    sw, sh = src_w - (src_w % 2), src_h - (src_h % 2)
    if target_aspect >= sw / sh:                 # wider target -> trim top/bottom
        cw = sw
        ch = int(round(cw / target_aspect))
        ch -= ch % 2
        ch = max(2, min(ch, sh))
    else:                                        # taller target -> trim left/right
        ch = sh
        cw = int(round(ch * target_aspect))
        cw -= cw % 2
        cw = max(2, min(cw, sw))
    return cw, ch


# --------------------------------------------------------------------------- #
# Embedded subtitle extraction (ffprobe/ffmpeg), ported from subExtractor.ps1
# --------------------------------------------------------------------------- #
# Only text codecs convert cleanly to .srt; image subs (PGS/VobSub) need OCR.
SUB_TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}

# 2-letter language -> the codes ffprobe might report, so "--sub-lang es" matches "spa".
_LANG_ALIASES = {
    "en": {"en", "eng"}, "es": {"es", "spa"}, "fr": {"fr", "fra", "fre"},
    "de": {"de", "deu", "ger"}, "it": {"it", "ita"}, "pt": {"pt", "por"},
    "nl": {"nl", "nld", "dut"}, "ja": {"ja", "jpn"}, "zh": {"zh", "zho", "chi"},
    "ru": {"ru", "rus"}, "ko": {"ko", "kor"}, "sv": {"sv", "swe"},
    "da": {"da", "dan"}, "no": {"no", "nor"}, "fi": {"fi", "fin"},
    "pl": {"pl", "pol"}, "ar": {"ar", "ara"}, "he": {"he", "heb", "iw"},
    "tr": {"tr", "tur"}, "cs": {"cs", "ces", "cze"}, "hi": {"hi", "hin"},
}
_LANG_CANON = {code: two for two, codes in _LANG_ALIASES.items() for code in codes}


def _canon_lang(code: str) -> str:
    return _LANG_CANON.get((code or "").lower().strip(), (code or "").lower().strip())


def probe_subtitle_streams(video: str) -> List[dict]:
    """Return subtitle streams with index, codec, language, title, forced/sdh flags."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "s",
         "-show_entries",
         "stream=index,codec_name:stream_tags=language,title:"
         "stream_disposition=forced,hearing_impaired",
         "-of", "json", video],
        capture_output=True, text=True,
    )
    try:
        data = json.loads(out.stdout or "{}")
    except json.JSONDecodeError:
        return []
    streams = []
    for s in data.get("streams", []):
        tags = s.get("tags", {}) or {}
        disp = s.get("disposition", {}) or {}
        title = tags.get("title") or ""
        tl = title.lower()
        streams.append({
            "index": s.get("index"),
            "codec": (s.get("codec_name") or "").lower(),
            "lang": (tags.get("language") or "und").lower(),
            "title": title,
            "forced": bool(disp.get("forced")) or ("forced" in tl),
            "sdh": (bool(disp.get("hearing_impaired")) or "sdh" in tl
                    or "hearing" in tl),
        })
    return streams


def describe_subtitle_streams(streams: List[dict]) -> str:
    lines = []
    for s in streams:
        flags = []
        if s["sdh"]:
            flags.append("SDH")
        if s["forced"]:
            flags.append("forced")
        text = "text" if s["codec"] in SUB_TEXT_CODECS else "image/OCR-only"
        lines.append(f"  index {s['index']:>2}  {s['lang']:<4} {s['codec']:<8} "
                     f"[{text}]  {'/'.join(flags):<10} {s['title']}")
    return "\n".join(lines) if lines else "  (no subtitle streams)"


def select_subtitle_stream(streams: List[dict], langs: List[str],
                           want_index: Optional[int]) -> Optional[dict]:
    """
    Pick one stream, mirroring subExtractor.ps1's preference: preferred language
    (SDH first), then 'und', with forced tracks avoided; single-stream fallback.
    SDH is always preferred (it's integral to the graphic-novel feel); to use a
    non-SDH track, pass it explicitly via --subtitles.
    """
    if want_index is not None:                       # explicit override
        for s in streams:
            if s["index"] == want_index:
                if s["codec"] not in SUB_TEXT_CODECS:
                    raise SystemExit(
                        f"Stream {want_index} is '{s['codec']}', not a text subtitle "
                        f"(image subs need OCR; give an external --subtitles .srt).")
                return s
        raise SystemExit(f"No subtitle stream with index {want_index} in the file.")

    pool = [s for s in streams if s["codec"] in SUB_TEXT_CODECS]
    if not pool:
        return None

    prefs = [_canon_lang(l) for l in langs]

    def base(s: dict) -> int:
        if _canon_lang(s["lang"]) in prefs:
            return 0
        return 5 if s["lang"] == "und" else 30

    def score(s: dict) -> int:
        adj = -1 if s["sdh"] else 0                  # always prefer SDH
        if s["forced"]:
            adj += 50
        return base(s) + adj

    # Only preferred-language or 'und' tracks qualify; SDH/forced just rank them.
    matched = [s for s in pool if base(s) < 30]
    if matched:
        return min(matched, key=score)
    if len(pool) == 1:                               # single-stream fallback
        return pool[0]
    return None                                      # ambiguous: caller reports


def extract_subtitle(video: str, index: int, out_path: str) -> None:
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", video,
         "-map", f"0:{index}", "-f", "srt", out_path],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        raise SystemExit(f"Subtitle extraction failed (stream {index}): "
                         f"{r.stderr.strip()[:300]}")


_FFLOG = None                      # path for per-grab command/timing log (diagnostics)
_FFLOG_LOCK = threading.Lock()
_HWACCEL_DISABLED = False          # set if hwaccel keeps failing -> software for rest of run
_HWACCEL_FAILS = 0


def _fflog(cmd, dt, result):
    if not _FFLOG:
        return
    line = (f"{time.strftime('%H:%M:%S')}  {dt:7.2f}s  {result:9}  "
            f"{subprocess.list2cmdline(cmd) if isinstance(cmd, list) else cmd}\n")
    try:
        with _FFLOG_LOCK:
            with open(_FFLOG, "a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass


_HW_DL_FMT = "nv12"                # download format for hwaccel, set per-run from probe


def _hw_download_format(pix_fmt: str) -> str:
    """Pick the hwdownload target matching the source bit depth. 10-bit decodes to
    a p010 surface, 8-bit to nv12. (Codec doesn't matter; bit depth does.)"""
    p = (pix_fmt or "").lower()
    if "10le" in p or "10be" in p:
        return "p010le"
    if "12le" in p or "12be" in p:
        return "p012le"
    return "nv12"


def _hw_decode(hwaccel, crop, width):
    """Return (input_args, vf_string) for a given hwaccel. Hardware decoders emit
    GPU-memory frames, so we download to system memory (hwdownload) before the
    software crop/scale — otherwise the filter graph fails."""
    scale = f"{crop}scale={width}:-2:flags=lanczos"
    hw = (hwaccel or "").lower()
    if not hw or hw == "none":
        return [], scale
    # accelerator -> the -hwaccel_output_format that pairs with it
    out_fmt = {"qsv": "qsv", "d3d11va": "d3d11", "dxva2": "dxva2_vld",
               "cuda": "cuda", "vaapi": "vaapi"}.get(hw)
    if out_fmt:
        # hwdownload needs ONE format matching the GPU surface; chosen per-file from
        # the source bit depth (_HW_DL_FMT). Unsupported cases fall back to software.
        return (["-hwaccel", hw, "-hwaccel_output_format", out_fmt],
                f"hwdownload,format={_HW_DL_FMT},{scale}")
    return ["-hwaccel", hw], scale        # auto / unknown: best effort


def _try_ffmpeg_frame(seek_args, width, timeout, crop="",
                      hwaccel="") -> Tuple[Optional[Image.Image], str]:
    """Run one ffmpeg attempt. Returns (image, "") on success or (None, reason)."""
    hw_in, vf = _hw_decode(hwaccel, crop, width)
    cmd = [
        "ffmpeg", "-nostdin", "-loglevel", "error", *hw_in, *seek_args,
        "-frames:v", "1", "-vf", vf,
        "-c:v", "png", "-f", "image2pipe", "-",
    ]
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        _fflog(cmd, time.time() - t0, "timeout")
        return None, f"timed out after {timeout:.0f}s (killed)"
    dt = time.time() - t0
    if proc.returncode == 0 and proc.stdout:
        try:
            img = Image.open(io.BytesIO(proc.stdout)).convert("RGB")
            _fflog(cmd, dt, "ok")
            return img, ""
        except Exception as e:               # truncated/garbled pipe
            _fflog(cmd, dt, "decode-err")
            return None, f"decode error: {e}"
    _fflog(cmd, dt, "fail")
    return None, proc.stderr.decode(errors="replace").strip() or "no frame emitted"


def _grab_attempt(video, t, width, timeout, crop, hwaccel, quick=False):
    """Try seek strategies for a given hwaccel. `quick`=one primary attempt only
    (used to probe hwaccel cheaply before committing).

    Strategy order matters. Modern ffmpeg's *input* seek (`-ss` before `-i`) is
    already frame-accurate: it jumps to the preceding keyframe and decodes forward
    only as far as `t` (<= one GOP), so it's tried FIRST — it's both accurate and
    cheap. The old recipe (input-seek 5s early, then output-seek 5s forward) forced
    a fixed 5-second decode on *every* grab to guarantee accuracy on ancient ffmpeg;
    that made each grab 5-7x slower for no accuracy gain on current builds. It's
    kept only as a FALLBACK, with a small preroll, for the rare file whose index
    makes a bare input seek land short. Output seek is the last resort near t=0.
    (The whole-file batch path in _extract_frames_batched is separate and unchanged;
    it remains the right tool for dense whole-film conversion.)"""
    preroll = 1.0
    last_err = ""
    nudges = (0.0,) if quick else (0.0, 0.5, -0.5)
    for nudge in nudges:
        tt = max(0.0, t + nudge)
        strategies = [["-ss", f"{tt:.3f}", "-i", video]]          # accurate input seek (fast)
        if tt > preroll:                                          # fallback: short preroll hybrid
            strategies.append(["-ss", f"{tt - preroll:.3f}", "-i", video,
                               "-ss", f"{preroll:.3f}"])
        if tt <= 90.0:                                            # last resort near start
            strategies.append(["-i", video, "-ss", f"{tt:.3f}"])  # accurate output seek
        if quick:
            strategies = strategies[:1]
        for seek in strategies:
            img, err = _try_ffmpeg_frame(seek, width, timeout, crop, hwaccel)
            if img is not None:
                return img, ""
            last_err = err
    return None, last_err


def grab_frame(video: str, t: float, width: int, timeout: float = 20.0,
               crop: str = "", hwaccel: str = "") -> Image.Image:
    """
    Decode one frame at time `t`, scaled to `width`.

    If `hwaccel` is set, one cheap hardware attempt is made first; on failure it
    falls straight to software (and, after a few failures, disables hwaccel for the
    rest of the run) so a misconfigured accelerator can't multiply the work.
    """
    global _HWACCEL_DISABLED, _HWACCEL_FAILS
    t = max(0.0, t)
    if hwaccel and hwaccel != "none" and not _HWACCEL_DISABLED:
        img, err = _grab_attempt(video, t, width, timeout, crop, hwaccel, quick=True)
        if img is not None:
            _HWACCEL_FAILS = 0
            return img
        _HWACCEL_FAILS += 1
        if _HWACCEL_FAILS >= 3:               # clearly not working here
            _HWACCEL_DISABLED = True
            _fflog(f"# hwaccel {hwaccel!r} disabled after repeated failures "
                   f"({err[:80]}); using software decode", 0.0, "note")
    img, err = _grab_attempt(video, t, width, timeout, crop, "")   # software
    if img is None:
        raise RuntimeError(f"no frame at t={t:.2f}s after retries: {err[:200]}")
    return img


def _rmtree(path: str, attempts: int = 8) -> None:
    """Remove a working directory. On Windows a virus scanner can hold a file that
    was written moments ago, so retry briefly before giving up (best effort)."""
    for i in range(attempts):
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return
        time.sleep(0.1 * (i + 1))


# --------------------------------------------------------------------------- #
# Panel planning: which timestamps do we capture?
# --------------------------------------------------------------------------- #
def _caption_capacity(frame_w: int, frame_h: float, font) -> Tuple[float, int]:
    """Return (max_text_width_px, max_displayed_lines_per_panel) matching
    draw_caption's geometry, so planning and rendering agree."""
    pad = int(frame_w * 0.03)
    max_text_w = frame_w - 2 * pad
    ascent, descent = font.getmetrics()
    line_h = ascent + descent
    gap = int(line_h * 0.2)
    avail = frame_h - 2 * pad                        # caption may fill the frame
    lines_per_panel = max(1, int((avail + gap) / (line_h + gap)))
    return max_text_w, lines_per_panel


def _even_chunks(items: List, n: int) -> List[List]:
    """Split `items` into n contiguous chunks as evenly sized as possible."""
    base, extra = divmod(len(items), n)
    chunks, idx = [], 0
    for i in range(n):
        size = base + (1 if i < extra else 0)
        chunks.append(items[idx:idx + size])
        idx += size
    return chunks


def build_plan(cues: List[Cue], duration: float, offset: float, interval: float,
               font, frame_w: int, frame_h: float) -> List[Panel]:
    """
    One or more panels per subtitle cue, plus gap-fillers so no two consecutive
    panels are more than `interval`s apart.

    A cue whose caption is too tall to fit one panel is split across N
    time-progressed panels (distinct frames sampled evenly across the cue's
    window), each carrying an equal-ish chunk of the wrapped lines — so text is
    never dropped and font size stays constant.
    """
    panels: List[Panel] = []
    safe_end = max(0.0, duration - 1.0)
    max_text_w, lines_per_panel = _caption_capacity(frame_w, frame_h, font)

    # 1) Subtitle panels (split when the caption overflows a single frame).
    for c in cues:
        lines = wrap_lines(c.text, font, max_text_w)
        n = max(1, -(-len(lines) // lines_per_panel))   # ceil division
        chunks = _even_chunks(lines, n)
        if n == 1:
            t = c.start + offset
            if t >= c.end:                      # offset overshoots a very short cue
                t = (c.start + c.end) / 2.0
            panels.append(Panel(time=min(t, safe_end), text="\n".join(chunks[0])))
        else:
            span = c.end - c.start              # spread frames across the whole cue
            for i, chunk in enumerate(chunks):
                t = c.start + (i + 0.5) * span / n
                panels.append(Panel(time=min(t, safe_end), text="\n".join(chunk)))

    sub_times = sorted(p.time for p in panels)

    # 2) Gap fillers. Walk boundaries [0, t0, t1, ..., duration] and drop a frame
    #    every `interval` seconds inside any gap longer than `interval`.
    margin = 2.0  # don't place a filler right on top of the next subtitle
    boundaries = [0.0] + sub_times + [duration]
    for a, b in zip(boundaries[:-1], boundaries[1:]):
        t = a + interval
        while t < b - margin:
            panels.append(Panel(time=t, text=None))
            t += interval

    panels.sort(key=lambda p: p.time)
    for i, p in enumerate(panels):
        p.index = i
    return panels


# --------------------------------------------------------------------------- #
# Caption overlay
# --------------------------------------------------------------------------- #
def _font_search_dirs() -> List[str]:
    dirs = []
    if os.name == "nt":
        win = os.environ.get("WINDIR", "C:\\Windows")
        dirs.append(os.path.join(win, "Fonts"))
        local = os.environ.get("LOCALAPPDATA")
        if local:
            dirs.append(os.path.join(local, "Microsoft", "Windows", "Fonts"))
    dirs += [
        "/usr/share/fonts", "/usr/local/share/fonts",
        os.path.expanduser("~/.fonts"),
        os.path.expanduser("~/.local/share/fonts"),
        "/Library/Fonts", "/System/Library/Fonts",
        os.path.expanduser("~/Library/Fonts"),
    ]
    return [d for d in dirs if d and os.path.isdir(d)]


def _find_font_by_name(name: str) -> Optional[str]:
    """Resolve a font *name* (e.g. 'Comic Neue Bold') to a file on this OS."""
    target = re.sub(r"[\s_-]+", "", name).lower()
    exts = (".ttf", ".otf", ".ttc")
    substr = None
    for d in _font_search_dirs():
        for root, _dirs, files in os.walk(d):
            for fn in files:
                if not fn.lower().endswith(exts):
                    continue
                stem = re.sub(r"[\s_-]+", "", os.path.splitext(fn)[0]).lower()
                if stem == target:                       # exact match wins
                    return os.path.join(root, fn)
                if substr is None and target in stem:
                    substr = os.path.join(root, fn)
    return substr


def _load_font(font: Optional[str], size: int) -> ImageFont.FreeTypeFont:
    candidates: List[str] = []
    if font:
        if os.path.exists(font):                         # a path was given
            candidates.append(font)
        else:                                            # treat it as a name
            found = _find_font_by_name(font)
            if found:
                candidates.append(found)
            else:
                print(f"  NOTE: font '{font}' not found; falling back to a default.")
    candidates += [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",   # macOS
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "C:\\Windows\\Fonts\\arialbd.ttf",                       # Windows
        "C:\\Windows\\Fonts\\arial.ttf",
    ]
    for c in candidates:
        if c and os.path.exists(c):
            try:
                return ImageFont.truetype(c, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _break_word(word: str, font, max_w: float) -> List[str]:
    """Break a single over-wide token into character-level pieces that each fit."""
    pieces, cur = [], ""
    for ch in word:
        if not cur or font.getlength(cur + ch) <= max_w:
            cur += ch
        else:
            pieces.append(cur)
            cur = ch
    if cur:
        pieces.append(cur)
    return pieces


def wrap_lines(text: str, font, max_w: float) -> List[str]:
    """
    Wrap `text` to `max_w` in *displayed* lines. Authored newlines are hard breaks;
    within each, words wrap on spaces, and a lone token wider than the line is
    broken at the character level (last resort) so no line ever exceeds max_w.
    """
    out: List[str] = []
    for segment in text.split("\n"):
        cur = ""
        for w in segment.split(" "):
            if not w:
                continue
            if font.getlength(w) > max_w:            # token too wide on its own
                if cur:
                    out.append(cur)
                    cur = ""
                pieces = _break_word(w, font, max_w)
                out.extend(pieces[:-1])
                cur = pieces[-1]
                continue
            trial = f"{cur} {w}".strip()
            if not cur or font.getlength(trial) <= max_w:
                cur = trial
            else:
                out.append(cur)
                cur = w
        if cur:                                      # hard break ends the line
            out.append(cur)
    return out


def draw_caption(img: Image.Image, text: str, font: ImageFont.FreeTypeFont,
                 mode: str = "bar", bar_opacity: int = 160) -> Image.Image:
    """
    Draw wrapped, outlined white caption text along the bottom.

    mode:
      bar     - translucent black bar behind the text (opacity = bar_opacity)
      none    - no backdrop; rely on the text outline for contrast
      outline - no backdrop; heavier outline + drop shadow for legibility
    """
    W, H = img.size
    draw = ImageDraw.Draw(img, "RGBA")
    pad = int(W * 0.03)
    max_text_w = W - 2 * pad

    lines = wrap_lines(text, font, max_text_w)
    ascent, descent = font.getmetrics()
    line_h = ascent + descent
    gap = int(line_h * 0.2)
    block_h = len(lines) * line_h + (len(lines) - 1) * gap

    bar_h = block_h + 2 * pad
    bar_top = H - bar_h
    if mode == "bar":
        draw.rectangle([0, bar_top, W, H],
                       fill=(0, 0, 0, max(0, min(255, bar_opacity))))

    if mode == "outline":
        stroke = max(2, int(font.size * 0.14))
        shadow_off = max(1, int(font.size * 0.06))
    else:
        stroke = max(1, int(font.size * 0.09))
        shadow_off = 0

    y = bar_top + pad
    for line in lines:
        lw = draw.textlength(line, font=font)
        x = (W - lw) / 2
        if shadow_off:                       # soft drop shadow (outline mode)
            draw.text((x + shadow_off, y + shadow_off), line, font=font,
                      fill=(0, 0, 0, 170), stroke_width=stroke,
                      stroke_fill=(0, 0, 0, 170))
        draw.text((x, y), line, font=font, fill=(255, 255, 255, 255),
                  stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        y += line_h + gap
    return img


# --------------------------------------------------------------------------- #
# Comic-book style presets (Pillow only)
# --------------------------------------------------------------------------- #
_screentone_cache: dict = {}


def _screentone(size: Tuple[int, int], cell: int = 6, radius: int = 2) -> Image.Image:
    """A tiled halftone dot pattern (black dots on white), cached per size."""
    key = (size, cell, radius)
    if key not in _screentone_cache:
        w, h = size
        tone = Image.new("L", size, 255)
        d = ImageDraw.Draw(tone)
        for y in range(0, h, cell):
            for x in range(0, w, cell):
                d.ellipse([x, y, x + 2 * radius, y + 2 * radius], fill=0)
        _screentone_cache[key] = tone.convert("RGB")
    return _screentone_cache[key]


def _posterize_base(img: Image.Image, bits: int = 3,
                    color: float = 1.35, contrast: float = 1.12) -> Image.Image:
    base = ImageEnhance.Color(img).enhance(color)
    base = ImageEnhance.Contrast(base).enhance(contrast)
    return ImageOps.posterize(base, bits)


def _ink_lines(img: Image.Image) -> Image.Image:
    """Line-art layer: white background with dark contour lines (RGB)."""
    gray = img.convert("L").filter(ImageFilter.GaussianBlur(0.6))
    lines = gray.filter(ImageFilter.CONTOUR)             # white bg, dark lines
    lines = lines.point(lambda v: 0 if v < 128 else 255)  # clean/sharpen
    return lines.convert("RGB")


def apply_style(img: Image.Image, style: str, grey_gamma: float = 1.0) -> Image.Image:
    """Apply a comic-book style preset to a frame (before captioning)."""
    if style == "none":
        return img
    if style == "grey":
        g = ImageOps.grayscale(img)
        g = ImageOps.autocontrast(g, cutoff=1)        # fix faded blacks/whites
        if grey_gamma and abs(grey_gamma - 1.0) > 1e-3:
            inv = 1.0 / grey_gamma                    # >1 lifts midtones (e-ink)
            lut = [max(0, min(255, int(255 * (i / 255) ** inv))) for i in range(256)]
            g = g.point(lut)
        return g.convert("RGB")
    base = _posterize_base(img)
    if style == "posterize":
        return base
    inked = ImageChops.multiply(base, _ink_lines(img))    # dark ink over flat color
    if style == "ink":
        return inked
    if style == "halftone":
        lum = img.convert("L")
        # darker regions get more dots
        shadow = lum.point(lambda v: max(0, min(255, (150 - v) * 2)))
        dotted = ImageChops.multiply(inked, _screentone(img.size))
        return Image.composite(dotted, inked, shadow)
    return img


# --------------------------------------------------------------------------- #
# Frame production (parallel)
# --------------------------------------------------------------------------- #
@dataclass
class RenderOpts:
    width: int
    quality: int
    resume: bool
    timeout: float
    style: str = "none"
    cap_mode: str = "bar"
    bar_opacity: int = 160
    grey_gamma: float = 1.0
    crop: str = ""
    hwaccel: str = ""


def _finish_panel(img, panel: Panel, font, out_dir: str, opts: RenderOpts) -> str:
    """Style + caption a raw frame image and save it as this panel's JPEG."""
    out_path = os.path.join(out_dir, f"panel_{panel.index:05d}.jpg")
    img = apply_style(img, opts.style, opts.grey_gamma)   # stylize BEFORE captioning
    if panel.text:
        img = draw_caption(img, panel.text, font, opts.cap_mode, opts.bar_opacity)
    img.save(out_path, "JPEG", quality=opts.quality, optimize=True)
    return out_path


def render_panel(video: str, panel: Panel, font, out_dir: str,
                 opts: RenderOpts) -> str:
    out_path = os.path.join(out_dir, f"panel_{panel.index:05d}.jpg")
    if opts.resume and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        return out_path                       # already rendered on a previous run
    img = grab_frame(video, panel.time, opts.width, opts.timeout, opts.crop,
                     opts.hwaccel)
    return _finish_panel(img, panel, font, out_dir, opts)


def _extract_frames_batched(video, uniq_frames, out_dir, opts, timeout):
    """One ffmpeg decode pass that emits ONLY the requested frame numbers (scaled/
    cropped, un-styled) as JPEGs. Returns {frame_number: path} or None on any
    failure (so the caller can fall back to per-frame grabbing)."""
    raw_dir = os.path.join(out_dir, "_raw")
    shutil.rmtree(raw_dir, ignore_errors=True)
    os.makedirs(raw_dir, exist_ok=True)
    # select fires once per target frame number; commas inside eq() are escaped so
    # they aren't read as filtergraph separators.
    terms = "+".join(f"eq(n\\,{fn})" for fn in uniq_frames)
    scale = f"scale={opts.width}:-2:flags=lanczos"
    hw = (opts.hwaccel or "").lower()
    out_fmt = {"qsv": "qsv", "d3d11va": "d3d11", "dxva2": "dxva2_vld",
               "cuda": "cuda", "vaapi": "vaapi"}.get(hw)
    hw_in = []
    if hw and hw != "none" and out_fmt:
        hw_in = ["-hwaccel", hw, "-hwaccel_output_format", out_fmt]
        # select on GPU frames first, so only the targets get downloaded.
        vf = f"select={terms},hwdownload,format={_HW_DL_FMT},{opts.crop}{scale}"
    else:
        vf = f"select={terms},{opts.crop}{scale}"
    pattern = os.path.join(raw_dir, "f_%06d.png")
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", *hw_in, "-i", video,
           "-vf", vf, "-vsync", "0", pattern]
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        _fflog(cmd, time.time() - t0, "timeout")
        return None
    dt = time.time() - t0
    if proc.returncode != 0:
        _fflog(cmd, dt, "fail")
        return None
    files = sorted(glob(os.path.join(raw_dir, "f_*.png")))
    _fflog(cmd, dt, f"ok x{len(files)}")
    if len(files) != len(uniq_frames):        # count mismatch -> unreliable
        return None
    return dict(zip(uniq_frames, files))


def produce_frames_batched(video, panels, font, out_dir, workers, quiet, opts):
    """Single-pass extraction: decode the film once, pull the exact per-panel
    frames, then style+caption them in parallel. Returns the same list as
    produce_frames, or None to signal the caller to fall back to per-frame."""
    fps, cfr = probe_fps(video)
    if not fps or not cfr:
        if not quiet:
            print("  (variable/unknown frame rate — using per-frame extraction)")
        return None

    os.makedirs(out_dir, exist_ok=True)
    fn_by_index = {p.index: max(0, int(round(p.time * fps))) for p in panels}
    uniq = sorted(set(fn_by_index.values()))
    dur = probe_duration(video) or 0.0
    timeout = max(900.0, dur * 6)             # generous ceiling for a whole-film pass
    if not quiet:
        print(f"  batched extract: one decode pass for {len(uniq)} unique frames "
              f"(fps {fps:.3f})…", flush=True)
    raw = _extract_frames_batched(video, uniq, out_dir, opts, timeout)
    if raw is None:
        if not quiet:
            print("  batched pass unavailable — using per-frame extraction.")
        return None

    results = {}                                  # panel.index -> path (index may be sparse)
    text_by_index = {p.index: p.text for p in panels}
    failures: List[Tuple[float, str]] = []
    done, total = 0, len(panels)

    def work(p):
        rp = raw.get(fn_by_index[p.index])
        if not rp:
            raise RuntimeError(f"missing extracted frame for panel {p.index}")
        with Image.open(rp) as im:
            img = im.convert("RGB")
        return _finish_panel(img, p, font, out_dir, opts)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(work, p): p.index for p in panels}
        for fut in as_completed(futs):
            idx = futs[fut]
            try:
                results[idx] = fut.result()
            except Exception as e:            # a bad panel must not sink the job
                failures.append((0.0, str(e)))
            done += 1
            if not quiet and (done % 10 == 0 or done == total):
                print(f"\r  frames: {done}/{total} ({100 * done / total:4.1f}%)  "
                      f"skipped: {len(failures)}", end="", flush=True)
    if not quiet:
        print()
    _rmtree(os.path.join(out_dir, "_raw"))
    return [(results[p.index], text_by_index[p.index]) for p in panels
            if results.get(p.index)]


def produce_frames(video: str, panels: List[Panel], font, out_dir: str,
                   workers: int, quiet: bool, opts: RenderOpts) -> List[str]:
    os.makedirs(out_dir, exist_ok=True)
    results = {}                                  # panel.index -> path (index may be sparse)
    time_by_index = {p.index: p.time for p in panels}
    text_by_index = {p.index: p.text for p in panels}
    failures: List[Tuple[float, str]] = []
    done = 0
    total = len(panels)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {
            ex.submit(render_panel, video, p, font, out_dir, opts): p.index
            for p in panels
        }
        for fut in as_completed(futs):
            idx = futs[fut]
            try:
                results[idx] = fut.result()
            except Exception as e:            # one bad frame must not sink the job
                failures.append((time_by_index[idx], str(e)))
            done += 1
            if not quiet and (done % 10 == 0 or done == total):
                pct = 100 * done / total
                print(f"\r  frames: {done}/{total} ({pct:4.1f}%)  "
                      f"skipped: {len(failures)}", end="", flush=True)
    if not quiet:
        print()
        if failures:
            print(f"  WARNING: skipped {len(failures)} un-grabbable frame(s):")
            for t, msg in failures[:8]:
                print(f"    - t={t:7.2f}s  {msg}")
            if len(failures) > 8:
                print(f"    - ... and {len(failures) - 8} more")
    return [(results[p.index], text_by_index[p.index]) for p in panels
            if results.get(p.index)]


# --------------------------------------------------------------------------- #
# Output assembly
# --------------------------------------------------------------------------- #
# A finished page image plus the real caption text and where each caption sits
# on the page (in image pixels, top-left origin) for the invisible text layer.
@dataclass
class OutputPage:
    image_path: str
    captions: List[Tuple[str, Tuple[float, float, float, float]]]  # (text, (x,y,w,h))


def _caption_band(x: float, y: float, w: float, h: float
                  ) -> Tuple[float, float, float, float]:
    """The bottom strip of a cell where the burned-in caption lives."""
    return (x, y + h * 0.78, w, h * 0.22)


def _letterbox(img: Image.Image, cell_w: int, cell_h: int,
               bg: Tuple[int, int, int]) -> Image.Image:
    """Fit `img` inside a cell_w x cell_h cell, preserving aspect, padding with bg."""
    if img.size == (cell_w, cell_h):
        return img
    iw, ih = img.size
    scale = min(cell_w / iw, cell_h / ih)
    nw, nh = max(1, round(iw * scale)), max(1, round(ih * scale))
    canvas = Image.new("RGB", (cell_w, cell_h), bg)
    canvas.paste(img.resize((nw, nh), Image.LANCZOS),
                 ((cell_w - nw) // 2, (cell_h - nh) // 2))
    return canvas


def pages_one_per_frame(frames: List[Tuple[str, Optional[str]]]) -> List[OutputPage]:
    """1x1 layout: each frame is its own page (image passed through untouched)."""
    pages = []
    for path, text in frames:
        caps = []
        if text:
            with Image.open(path) as im:
                w, h = im.size
            caps = [(text.replace("\n", " "), _caption_band(0, 0, w, h))]
        pages.append(OutputPage(path, caps))
    return pages


def compose_pages(frames: List[Tuple[str, Optional[str]]], cols: int, rows: int,
                  gutter: int, bg: Tuple[int, int, int], out_dir: str,
                  quality: int, quiet: bool,
                  gutter_y: Optional[int] = None) -> List[OutputPage]:
    """
    Tile frames into cols x rows grid pages (reading order: left-to-right,
    top-to-bottom). Page size fits the grid exactly; gutters (and the outer
    border) are drawn in `bg`. A partial final page leaves empty cells as bg.
    `gutter` is horizontal/side spacing; `gutter_y` (defaults to `gutter`) is the
    vertical spacing between stacked rows. Returns OutputPage objects carrying each
    caption's text and page rectangle.
    """
    os.makedirs(out_dir, exist_ok=True)
    per_page = cols * rows

    # Cell size = size of the first frame; other frames are letterboxed to match.
    with Image.open(frames[0][0]) as f0:
        cell_w, cell_h = f0.size
    if gutter < 0:                                   # auto: thin, ~1.5% of a cell
        gutter = max(6, round(cell_w * 0.015))
    gy = gutter if gutter_y is None else gutter_y

    page_w = cols * cell_w + (cols + 1) * gutter
    page_h = rows * cell_h + (rows + 1) * gy

    total_pages = (len(frames) + per_page - 1) // per_page
    pages: List[OutputPage] = []
    for pi in range(total_pages):
        page = Image.new("RGB", (page_w, page_h), bg)
        chunk = frames[pi * per_page:(pi + 1) * per_page]
        caps: List[Tuple[str, Tuple[float, float, float, float]]] = []
        for i, (fp, text) in enumerate(chunk):
            r, c = divmod(i, cols)
            x = gutter + c * (cell_w + gutter)
            y = gy + r * (cell_h + gy)
            with Image.open(fp) as im:
                tile = _letterbox(im.convert("RGB"), cell_w, cell_h, bg)
            page.paste(tile, (x, y))
            if text:
                caps.append((text.replace("\n", " "), _caption_band(x, y, cell_w, cell_h)))
        out = os.path.join(out_dir, f"page_{pi:05d}.jpg")
        page.save(out, "JPEG", quality=quality, optimize=True)
        pages.append(OutputPage(out, caps))
        if not quiet and (pi % 5 == 0 or pi == total_pages - 1):
            print(f"\r  pages: {pi + 1}/{total_pages}", end="", flush=True)
    if not quiet:
        print()
    return pages


# --------------------------------------------------------------------------- #
# Device presets
# --------------------------------------------------------------------------- #
@dataclass
class DevicePreset:
    screens: dict          # name -> (width, height) portrait screen resolution
    default_screen: str
    cols: int
    rows: int
    style: str             # "grey" (e-ink) or "none" (colour)
    grey_gamma: float
    fmt: str               # "pdf" or "epub"
    fixed_layout: bool     # pre-paginated EPUB (ignored for PDF)
    cap_mode: str          # "bar" / "none" / "outline"
    bar_opacity: int
    font_scale: float
    bg: str                # "black" or "white" gutter/border
    quality: int           # JPEG quality


DEVICE_PRESETS = {
    # E-ink: grayscale, fixed-layout EPUB, two stacked panels, sized to the screen.
    "kindle": DevicePreset(
        screens={"paperwhite": (1072, 1448), "pw5": (1236, 1648),
                 "oasis": (1264, 1680), "scribe": (1860, 2480)},
        default_screen="paperwhite", cols=1, rows=2, style="grey", grey_gamma=1.5,
        fmt="epub", fixed_layout=True, cap_mode="outline", bar_opacity=195,
        font_scale=0.06, bg="white", quality=50),
    # Phone: colour, scroll-friendly PDF, three stacked panels ~filling a 20:9 screen.
    "phone": DevicePreset(
        screens={"fhd": (1080, 2400), "qhd": (1440, 3200)},
        default_screen="fhd", cols=1, rows=3, style="none", grey_gamma=1.0,
        fmt="pdf", fixed_layout=False, cap_mode="outline", bar_opacity=160,
        font_scale=0.06, bg="white", quality=50),
}


def frame_width_for_screen(profile: Tuple[int, int], cols: int, rows: int,
                           aspect: float) -> int:
    """Per-frame capture width so a cols x rows page ~matches the device screen.
    `aspect` is the source frame width/height (16:9 == 1.778). Used by kindle."""
    wd, hd = profile
    page_aspect = (cols * aspect) / rows
    device_aspect = wd / hd
    if page_aspect >= device_aspect:          # width-constrained
        fw = wd / cols
    else:                                     # height-constrained
        fw = (hd / rows) * aspect
    return max(320, int(round(fw / 2) * 2))


def fit_panels_portrait(source_aspect: float, screen_w: int, screen_h: int,
                        gutter_px: int) -> Tuple[int, int, int, int]:
    """
    Geometric fit for a single column of stacked landscape frames on a PORTRAIT
    screen. Purely aspect-driven; resolution only caps the size.

    Fills the screen width (so it's never larger than the device can show), stacks
    the most frames whose guttered page still fits the screen height, then grows the
    vertical gutter slightly (capped at 2x the floor) to absorb leftover slack.

    Returns (rows, frame_width, gutter_x, gutter_y), all in pixels.
    """
    gx = max(6, gutter_px)                         # side margin (device-anchored floor)
    frame_w = max(2, screen_w - 2 * gx)
    frame_h = frame_w / source_aspect
    # largest N with N*frame_h + (N+1)*gx <= screen_h
    n = int((screen_h - gx) / (frame_h + gx))
    n = max(1, min(12, n))
    # grow the vertical gutter to soak up leftover height, but only a little
    gy = (screen_h - n * frame_h) / (n + 1)
    gy = int(round(max(gx, min(gy, 2 * gx))))
    frame_w = int(round(frame_w / 2) * 2)
    return n, frame_w, int(round(gx)), gy


def _register_pdf_font(font_path: Optional[str]) -> str:
    """Register a Unicode TTF with reportlab (so any language extracts). Fallback Helvetica."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    if font_path and os.path.splitext(font_path)[1].lower() in (".ttf", ".otf"):
        try:
            pdfmetrics.registerFont(TTFont("VGNText", font_path))
            return "VGNText"
        except Exception:
            pass
    return "Helvetica"


def _flate_wrap_images(path: str) -> None:
    """Losslessly Flate-wrap each JPEG (DCTDecode) image stream inside the PDF,
    reclaiming the ~5-16% that a plain .zip of the file would (content-dependent).
    The JPEG bytes are untouched (no re-encode); we just add an outer FlateDecode."""
    import zlib
    import pikepdf

    def _is_dct(filt):
        return (filt == pikepdf.Name.DCTDecode
                or (isinstance(filt, pikepdf.Array) and len(filt) == 1
                    and filt[0] == pikepdf.Name.DCTDecode))

    changed = False
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        for obj in pdf.objects:
            try:
                if (obj.get("/Subtype") == pikepdf.Name.Image
                        and _is_dct(obj.get("/Filter"))):
                    raw = obj.read_raw_bytes()            # the JPEG bytes as stored
                    obj.write(zlib.compress(raw, 9),
                              filter=pikepdf.Array([pikepdf.Name.FlateDecode,
                                                    pikepdf.Name.DCTDecode]))
                    changed = True
            except Exception:
                continue                                  # skip anything unexpected
        if changed:
            pdf.save(path)


def build_pdf(pages: List[OutputPage], out_path: str,
              text_layer: bool = True, font_path: Optional[str] = None,
              title: Optional[str] = None) -> None:
    from reportlab.pdfgen import canvas
    from reportlab import rl_config
    rl_config.useA85 = 0                  # store JPEGs raw, not ASCII85 (~25% smaller)
    font_name = _register_pdf_font(font_path) if text_layer else "Helvetica"
    c = canvas.Canvas(out_path, pageCompression=1)   # deflate content/text/structure
    c.setAuthor("")
    c.setSubject("")
    if title:
        c.setTitle(title)
    c.setCreator(f"video2graphicnovel {__version__}")
    for pg in pages:
        with Image.open(pg.image_path) as im:
            iw, ih = im.size
        c.setPageSize((iw, ih))               # 1 pt == 1 px
        c.drawImage(pg.image_path, 0, 0, width=iw, height=ih)   # JPEG embedded as-is
        if text_layer and pg.captions:
            for text, (x, y, w, h) in pg.captions:
                size = max(6.0, h * 0.35)
                to = c.beginText()
                to.setTextRenderMode(3)       # invisible: selectable/searchable only
                to.setFont(font_name, size)
                # PDF origin is bottom-left; place near the caption band's baseline.
                to.setTextOrigin(x + w * 0.04, ih - (y + h * 0.6))
                to.textLine(text)
                c.drawText(to)
        c.showPage()
    c.save()
    try:                                  # always: lossless image compression
        _flate_wrap_images(out_path)
    except ImportError:
        pass                              # pikepdf absent — PDF still valid, just larger


def build_epub(pages: List[OutputPage], out_path: str, title: str,
               fixed_layout: bool = False,
               viewport: Optional[Tuple[int, int]] = None,
               text_layer: bool = True, language: str = "en") -> None:
    """Write the pages as an image EPUB (see vgn.epub).

    Caption text goes in each image's alt text: invisible by spec, yet available to
    screen readers / TTS. (CSS-hidden body text is unreliable: many EPUB readers
    force colours or ignore positioning and show it anyway.)"""
    from .epub import write_image_epub
    items = []
    for i, pg in enumerate(pages):
        texts = [t for t, _rect in pg.captions] if text_layer else []
        items.append((pg.image_path, " / ".join(texts) if texts else f"Page {i + 1}"))
    write_image_epub(out_path, items, title=title, language=language,
                     fixed_layout=fixed_layout, viewport=viewport)


def split_into_volumes(pages: List[OutputPage],
                       max_bytes: Optional[int]) -> List[List[OutputPage]]:
    """
    Greedily pack pages into volumes so each volume's images stay under
    `max_bytes` (with headroom for container overhead). Pages are never split;
    a single page larger than the budget gets its own (over-limit) volume.
    """
    if not max_bytes:
        return [list(pages)]
    budget = int(max_bytes * 0.95)            # leave ~5% for PDF/EPUB overhead
    vols: List[List[OutputPage]] = []
    cur: List[OutputPage] = []
    cur_sz = 0
    for pg in pages:
        sz = os.path.getsize(pg.image_path)
        if cur and cur_sz + sz > budget:
            vols.append(cur)
            cur, cur_sz = [], 0
        cur.append(pg)
        cur_sz += sz
    if cur:
        vols.append(cur)
    return vols


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser(gui: bool = False):
    """Build the argument parser. When gui=True, use GooeyParser with widgets."""
    if gui:
        from gooey import GooeyParser
        ap = GooeyParser(
            prog="vgn",
            description="Turn a video + .srt into a PDF/EPUB graphic novel.")

        def _fk(widget, **opts):
            d = {"widget": widget}
            if opts:
                d["gooey_options"] = opts
            return d
    else:
        ap = argparse.ArgumentParser(
            prog="vgn",
            description="Turn a video + .srt into a PDF/EPUB graphic novel.")

        def _fk(widget, **opts):
            return {}

    g_io = ap.add_argument_group("Input / Output")
    g_dev = ap.add_argument_group("Device preset")
    g_sub = ap.add_argument_group("Subtitles")
    g_lay = ap.add_argument_group("Layout")
    g_sty = ap.add_argument_group("Style & captions")
    g_time = ap.add_argument_group("Frames & timing")
    g_adv = ap.add_argument_group("Advanced")

    # --- Input / Output ---
    g_io.add_argument("--video", required=True, help="Input video (mp4/mkv/...)",
                      **_fk("FileChooser"))
    g_io.add_argument("-o", "--output", default=None,
                      help="Output basename (default: same as the input video, "
                           "next to it)")
    g_io.add_argument("--format", choices=["pdf", "epub", "both"], default=None,
                      help="Output format (default: pdf; kindle preset forces epub)")
    g_io.add_argument("--title", default=None,
                      help="Book title stored in the PDF/EPUB metadata "
                           "(default: the output file name)")

    # --- Device preset ---
    g_dev.add_argument("--device", default=None,
                       help="One-shot preset: 'kindle' (grayscale fixed-layout EPUB), "
                            "'phone' (colour scroll PDF), or 'custom,WIDTH,HEIGHT' to "
                            "auto-fit panels to any portrait screen "
                            "(e.g. custom,1125,2436). Individual flags still override.")

    # --- Subtitles ---
    g_sub.add_argument("--subtitles", default=None,
                       help="External .srt (SDH preferred). If omitted, an embedded "
                            "text subtitle is auto-extracted from the video.",
                       **_fk("FileChooser"))
    g_sub.add_argument("--sub-lang", default="en",
                       help="Preferred subtitle language(s), comma-separated, for "
                            "auto-extraction (default en; SDH always preferred). "
                            "e.g. 'es' or 'es,en'")
    g_sub.add_argument("--sub-stream", type=int, default=None,
                       help="Force a specific subtitle stream index (see --list-subs)")
    g_sub.add_argument("--list-subs", action="store_true",
                       help="List the video's subtitle streams and exit")
    g_sub.add_argument("--keep-subs", action="store_true",
                       help="Keep the auto-extracted .srt as <output>.<lang>.srt")
    g_sub.add_argument("--no-subs", action="store_true",
                       help="Make a caption-free book from interval frames only "
                            "(for videos with no usable subtitles)")

    # --- Layout ---
    g_lay.add_argument("--cols", type=int, default=None,
                       help="Panels per page horizontally (default 1)")
    g_lay.add_argument("--rows", type=int, default=None,
                       help="Panels per page vertically (default 1; presets auto-fit "
                            "to the source aspect)")
    g_lay.add_argument("--gutter", type=int, default=-1,
                       help="Gutter thickness in px (default: auto — 1.5%% of the "
                            "device short edge, or panel width for plain runs; used "
                            "as a floor when set)")
    g_lay.add_argument("--bg", choices=["black", "white"], default=None,
                       help="Gutter/background colour (default white)")
    g_lay.add_argument("--force-source-aspect", default=None, metavar="W:H",
                       help="Center-crop every frame to this aspect before layout "
                            "(e.g. 16:9 or 2.39). Crop only, no bars; the fit uses the "
                            "cropped aspect. Aggressive crops toward portrait soften.")
    g_lay.add_argument("--max-filesize", type=float, default=None,
                       help="Max size in MB per output file; larger results are split "
                            "into _vol01, _vol02, ... volumes")

    # --- Style & captions ---
    g_sty.add_argument("--style",
                       choices=["none", "posterize", "ink", "halftone", "grey"],
                       default=None,
                       help="Frame filter: comic styles or 'grey' for e-ink "
                            "(default none, or the device preset's choice)")
    g_sty.add_argument("--caption-bg", choices=["bar", "none", "outline"],
                       default=None,
                       help="Caption backdrop: translucent bar, none, or "
                            "outline+shadow (default bar)")
    g_sty.add_argument("--caption-bg-opacity", type=int, default=None,
                       help="Opacity 0-255 of the caption bar when --caption-bg=bar "
                            "(default 160)")
    g_sty.add_argument("--font", default=None,
                       help="Path to a .ttf, or a font name", **_fk("FileChooser"))
    g_sty.add_argument("--font-scale", type=float, default=None,
                       help="Caption font size as fraction of width (default 0.06)")
    g_sty.add_argument("--no-text-layer", dest="text_layer", action="store_false",
                       help="Real searchable/TTS caption text layer (on by default; "
                            "--no-text-layer disables it)")

    # --- Frames & timing ---
    g_time.add_argument("--offset", type=float, default=1.5,
                        help="Seconds after a cue's start to grab the frame "
                             "(default 1.5)")
    g_time.add_argument("--interval", type=float, default=5.0,
                        help="Max seconds between panels during silent stretches "
                             "(default 5)")
    g_time.add_argument("--width", type=int, default=None,
                        help="Output frame width in px, aspect preserved "
                             "(default 1280; auto-chosen by presets)")
    g_time.add_argument("--quality", type=int, default=None,
                        help="JPEG quality 1-100 (default 85; presets use 50)")
    g_time.add_argument("--start", type=float, default=0.0,
                        help="Only process from this time (s) — handy for testing")
    g_time.add_argument("--end", type=float, default=None,
                        help="Only process up to this time (s) — handy for testing")

    # --- Advanced ---
    g_adv.add_argument("--workers", type=int, default=4,
                       help="Parallel ffmpeg workers (default 4)")
    g_adv.add_argument("--seek-timeout", type=float, default=20.0,
                       help="Max seconds to spend grabbing one frame before skipping "
                            "it (default 20)")
    g_adv.add_argument("--hwaccel", default="none",
                       help="ffmpeg hardware decode: none (default), auto, qsv, "
                            "d3d11va, dxva2, cuda, vaapi. Offloads HEVC/H.264 decode "
                            "to the GPU; falls back to software per-frame if it fails.")
    g_adv.add_argument("--log-ffmpeg", default=None, metavar="FILE",
                       help="Append every ffmpeg grab (command, wall-time, result) to "
                            "FILE — diagnostics for slow/odd extraction.")
    g_adv.add_argument("--no-batch", action="store_true",
                       help="Disable single-pass batched extraction; grab each frame "
                            "individually (slower, but a fallback if batching misbehaves).")
    g_adv.add_argument("--keep-frames", action="store_true",
                       help="Keep the intermediate frame JPGs")
    g_adv.add_argument("--frames-only", action="store_true",
                       help="Stop after rendering the captioned panel frames into "
                            "<output>_frames (no pages, no PDF/EPUB). Used by the web "
                            "app's live reader.")
    g_adv.add_argument("--resume", action="store_true",
                       help="Reuse frames already in <output>_frames and only render "
                            "the missing ones (also implies --keep-frames)")
    g_adv.add_argument("--quiet", action="store_true")
    if not gui:
        ap.add_argument("--version", action="version",
                        version=f"%(prog)s {__version__}")
    return ap


def main(argv=None):
    run(build_parser().parse_args(argv))


def run(args):
    if not os.path.exists(args.video):
        raise SystemExit(f"File not found: {args.video}")

    # Default output basename = the input video's path without its extension,
    # so Movie.mkv -> Movie.pdf / Movie.epub next to the source.
    if not args.output:
        args.output = os.path.splitext(args.video)[0]

    # --- List embedded subtitle streams and exit ---
    if args.list_subs:
        streams = probe_subtitle_streams(args.video)
        print(f"Subtitle streams in {os.path.basename(args.video)}:")
        print(describe_subtitle_streams(streams))
        return

    # --- Resolve the subtitle source: external file, or auto-extract embedded ---
    subs_path = args.subtitles
    temp_sub = None
    if args.no_subs:
        if subs_path and not args.quiet:
            print("NOTE: --no-subs given, ignoring --subtitles")
        subs_path = None
    elif subs_path:
        if not os.path.exists(subs_path):
            raise SystemExit(f"File not found: {subs_path}")
    else:
        langs = [l.strip() for l in args.sub_lang.split(",") if l.strip()] or ["en"]
        streams = probe_subtitle_streams(args.video)
        if not streams:
            raise SystemExit(
                "No embedded subtitle streams found. Provide --subtitles PATH "
                "(image-based subs such as PGS/VobSub need OCR, which vgn can't do).")
        chosen = select_subtitle_stream(streams, langs, args.sub_stream)
        if not chosen:
            raise SystemExit(
                "Couldn't pick a subtitle automatically. Available streams:\n"
                + describe_subtitle_streams(streams)
                + "\nNarrow it with --sub-lang, or force one with "
                  "--sub-stream <index>.")
        if args.keep_subs:
            subs_path = f"{args.output}.{chosen['lang']}.srt"
        else:
            fd, subs_path = tempfile.mkstemp(suffix=".srt", prefix="vgn_sub_")
            os.close(fd)
            temp_sub = subs_path
        if not args.quiet:
            tag = " SDH" if chosen["sdh"] else ""
            print(f"Extracting subs: stream {chosen['index']} "
                  f"({chosen['lang']} {chosen['codec']}{tag}) -> {subs_path}")
        extract_subtitle(args.video, chosen["index"], subs_path)

    # --- Resolve effective options (a --device preset fills in unset ones) ---
    aspect, src_w, src_h = probe_video_info(args.video)   # 16:9 == 1.778

    # Pick the hwaccel download format to match this file's bit depth (8- vs 10-bit).
    if args.hwaccel and args.hwaccel != "none":
        global _HW_DL_FMT
        _HW_DL_FMT = _hw_download_format(probe_pix_fmt(args.video))
        if not args.quiet:
            print(f"HW decode      : {args.hwaccel} (download {_HW_DL_FMT})")

    # Optional center-crop to a forced aspect (crop only, no bars). The fit engine
    # then works off the CROPPED aspect, as if the source were natively that shape.
    crop_filter = ""
    if args.force_source_aspect:
        ta = parse_aspect(args.force_source_aspect)
        cw, ch = center_crop_dims(src_w, src_h, ta)
        crop_filter = f"crop={cw}:{ch},"
        aspect = cw / ch
        if not args.quiet:
            print(f"Force aspect   : center-crop {src_w}x{src_h} -> {cw}x{ch} "
                  f"({aspect:.3f}:1)")

    # Parse --device: a named preset, or "custom,WIDTH,HEIGHT" (portrait only).
    preset = None
    custom_res = None
    device_kind = None
    if args.device:
        parts = [p.strip() for p in str(args.device).split(",")]
        name = parts[0].lower()
        if name == "custom":
            if len(parts) != 3:
                raise SystemExit("--device custom needs width,height, e.g. "
                                 "--device custom,1125,2436")
            try:
                cw, ch = int(parts[1]), int(parts[2])
            except ValueError:
                raise SystemExit("--device custom resolution must be integers: "
                                 "custom,WIDTH,HEIGHT")
            if cw > ch:
                raise SystemExit(f"--device custom must be portrait: WIDTH <= HEIGHT "
                                 f"(got {cw}x{ch}). Landscape isn't supported.")
            custom_res = (cw, ch)
            device_kind = "custom"
        elif name in DEVICE_PRESETS:
            preset = DEVICE_PRESETS[name]
            device_kind = name
        else:
            raise SystemExit(f"--device must be {', '.join(DEVICE_PRESETS)}, or "
                             f"'custom,WIDTH,HEIGHT'")

    # Screen resolution that drives panel-fit + sizing (preset screen or custom).
    if custom_res:
        screen_res = custom_res
    elif preset:
        screen_res = preset.screens[preset.default_screen]
    else:
        screen_res = None

    # Non-geometric options (custom has no preset, so these fall back to globals).
    cols = args.cols if args.cols is not None else (preset.cols if preset else 1)
    fmt = args.format or (preset.fmt if preset else "pdf")
    style = args.style or (preset.style if preset else "none")
    cap_mode = args.caption_bg or (preset.cap_mode if preset else "bar")
    bg_name = args.bg or (preset.bg if preset else "white")
    quality = (args.quality if args.quality is not None
               else (preset.quality if preset else 85))
    bar_opacity = (args.caption_bg_opacity if args.caption_bg_opacity is not None
                   else (preset.bar_opacity if preset else 160))
    font_scale = (args.font_scale if args.font_scale is not None
                  else (preset.font_scale if preset else 0.06))
    grey_gamma = preset.grey_gamma if (preset and style == "grey") else 1.0
    fixed_layout = fmt in ("epub", "both")   # page == screen: always on for EPUB

    # Geometry: rows, per-frame width, and gutters.
    gutter_x = args.gutter
    gutter_y = None
    if device_kind == "kindle":
        # Kindle keeps its bespoke anchor sizing (unchanged).
        rows = (args.rows if args.rows is not None
                else max(1, min(8, round(preset.rows * aspect * 9 / 16))))
        width = (args.width if args.width is not None
                 else frame_width_for_screen(screen_res, cols, rows, aspect))
    elif device_kind in ("phone", "custom"):
        # Aspect-driven geometric fit into a portrait screen.
        w, h = screen_res
        gfloor = max(6, round(w * 0.015))            # gutter floor = 1.5% short edge
        if args.gutter and args.gutter > 0:
            gfloor = max(gfloor, args.gutter)
        n_fit, fw, gx, gy = fit_panels_portrait(aspect, w, h, gfloor)
        cols = 1
        rows = args.rows if args.rows is not None else n_fit
        if args.rows is not None:                    # honour a forced count
            frame_h = fw / aspect
            gy = int(round(max(gx, min((h - rows * frame_h) / (rows + 1), 2 * gx))))
        gutter_x, gutter_y = gx, gy
        width = args.width if args.width is not None else fw
    else:
        rows = args.rows if args.rows is not None else 1
        width = args.width if args.width is not None else 1280

    if cols < 1 or rows < 1:
        raise SystemExit("--cols and --rows must be >= 1")

    if (preset or custom_res) and not args.quiet:
        label = args.device if custom_res else f"{args.device}/{preset.default_screen}"
        w, h = screen_res
        auto = " (auto)" if args.rows is None else ""
        gtxt = f", gutter {gutter_x}/{gutter_y}px" if gutter_y is not None else ""
        print(f"Device         : {label} {w}x{h}, source {aspect:.2f}:1, "
              f"{cols}x{rows} panels{auto}{gtxt}, style={style}, {fmt}"
              + (" (fixed-layout)" if fixed_layout else ""))

    duration = probe_duration(args.video)
    end = args.end if args.end is not None else duration
    cues = parse_srt(subs_path) if subs_path else []
    cues = [c for c in cues if c.start <= end]    # NB: start-time trim is applied to
                                                  # PANELS below (line ~1642) so panel.index
                                                  # stays global/stable when --start is used

    plan_duration = min(end, duration)
    # Font + frame geometry are needed up front so build_plan can split captions
    # that would overflow a single panel into multiple time-progressed panels.
    font_size = max(12, int(width * font_scale))
    font = _load_font(args.font, font_size)
    font_path = getattr(font, "path", None)
    frame_h = width / aspect

    panels = build_plan(cues, plan_duration, args.offset, args.interval,
                        font, width, frame_h)
    panels = [p for p in panels if p.time >= args.start]

    n_sub = sum(1 for p in panels if p.text)
    n_gap = len(panels) - n_sub
    if not args.quiet:
        print(f"Video duration : {duration:.1f}s")
        print(f"Subtitle cues  : {len(cues)}")
        print(f"Panels planned : {len(panels)}  ({n_sub} captioned, {n_gap} gap-fillers)")

    if not panels:
        raise SystemExit("No panels to render — check your inputs / time range.")

    frames_dir = f"{args.output}_frames"
    global _FFLOG
    if args.log_ffmpeg:
        _FFLOG = args.log_ffmpeg
    opts = RenderOpts(width=width, quality=quality, resume=args.resume,
                      timeout=args.seek_timeout, style=style,
                      cap_mode=cap_mode, bar_opacity=bar_opacity,
                      grey_gamma=grey_gamma, crop=crop_filter,
                      hwaccel=args.hwaccel)
    frames = None
    if not args.no_batch and not args.resume:
        frames = produce_frames_batched(args.video, panels, font, frames_dir,
                                        args.workers, args.quiet, opts)
    if frames is None:
        frames = produce_frames(args.video, panels, font, frames_dir,
                                args.workers, args.quiet, opts)

    if not frames:
        raise SystemExit("No frames were produced — nothing to assemble.")

    if args.frames_only:
        if temp_sub:
            try:
                os.remove(temp_sub)
            except OSError:
                pass
        if not args.quiet:
            print(f"Frames written to {frames_dir}")
        return

    # Lay frames out into grid pages (1x1 => pass frames straight through).
    pages_dir = None
    if cols * rows > 1:
        bg = (0, 0, 0) if bg_name == "black" else (255, 255, 255)
        pages_dir = f"{args.output}_pages"
        if not args.quiet:
            print(f"Composing {cols}x{rows} pages...")
        pages = compose_pages(frames, cols, rows, gutter_x,
                              bg, pages_dir, quality, args.quiet,
                              gutter_y=gutter_y)
    else:
        pages = pages_one_per_frame(frames)

    # Viewport for fixed-layout EPUB = size of a composed page.
    viewport = None
    if fixed_layout:
        with Image.open(pages[0].image_path) as p0:
            viewport = p0.size

    # Split into size-limited volumes (one volume if no --max-filesize).
    max_bytes = int(args.max_filesize * 1024 * 1024) if args.max_filesize else None
    volumes = split_into_volumes(pages, max_bytes)
    nvol = len(volumes)
    if nvol > 1 and not args.quiet:
        print(f"Splitting into {nvol} volumes (<= {args.max_filesize:g} MB each)")

    made = []
    book_title = args.title or os.path.basename(args.output)
    book_lang = ([l.strip() for l in (args.sub_lang or "en").split(",") if l.strip()]
                 or ["en"])[0]
    for vi, vol in enumerate(volumes):
        base = args.output if nvol == 1 else f"{args.output}_vol{vi + 1:02d}"
        if fmt in ("pdf", "both"):
            pdf_path = f"{base}.pdf"
            vtitle = book_title if nvol == 1 else f"{book_title} (vol. {vi + 1})"
            build_pdf(vol, pdf_path, text_layer=args.text_layer, font_path=font_path,
                      title=vtitle)
            made.append(pdf_path)
        if fmt in ("epub", "both"):
            epub_path = f"{base}.epub"
            vtitle = book_title if nvol == 1 else f"{book_title} (vol. {vi + 1})"
            build_epub(vol, epub_path, vtitle,
                       fixed_layout=fixed_layout, viewport=viewport,
                       text_layer=args.text_layer, language=book_lang)
            made.append(epub_path)

    if not args.keep_frames and not args.resume:
        for fp, _txt in frames:
            try:
                os.remove(fp)
            except OSError:
                pass
        _rmtree(frames_dir)
    if pages_dir:                    # composed page images are always disposable
        for pg in pages:
            try:
                os.remove(pg.image_path)
            except OSError:
                pass
        _rmtree(pages_dir)
    if temp_sub:                     # remove the auto-extracted temp .srt
        try:
            os.remove(temp_sub)
        except OSError:
            pass

    if not args.quiet:
        for m in made:
            size_mb = os.path.getsize(m) / (1024 * 1024)
            flag = ""
            if max_bytes and os.path.getsize(m) > max_bytes:
                flag = "  !! OVER LIMIT (a single page likely exceeds the budget)"
            print(f"Wrote {m}  ({size_mb:.1f} MB){flag}")


def _launch_gui():
    try:
        from gooey import Gooey
    except ImportError:
        sys.exit(
            "No arguments given, and the GUI (Gooey) isn't installed.\n"
            "  Install the GUI:   pip install \"video2graphicnovel[gui]\"\n"
            "  Or use the CLI:    vgn --help")
    decorated = Gooey(
        program_name="Video \u2192 Graphic Novel",
        program_description="Turn a video + subtitles into a PDF or EPUB graphic novel",
        default_size=(880, 820),
        progress_regex=r"frames:\s+(?P<current>\d+)/(?P<total>\d+)",
        progress_expr="current / total * 100",
        clear_before_run=True,
        richtext_controls=False,   # avoid Gooey's rich console (breaks with colored>=2)
        show_success_modal=False,
    )(lambda: run(build_parser(gui=True).parse_args()))
    decorated()


def entry():
    """Console-script entry point: no arguments -> GUI, any arguments -> CLI."""
    if len(sys.argv) == 1:
        _launch_gui()
    else:
        main()


if __name__ == "__main__":
    entry()
