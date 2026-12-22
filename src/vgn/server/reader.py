"""
vgn.server.reader — real-time, page-by-page in-browser reading for the web app.

The converter decodes *every* frame up front to build a PDF/EPUB. Reading needs the
opposite: compute the whole page PLAN instantly (pure arithmetic, no video touched),
then get frames for the pages being viewed as fast as possible.

How it works: a ReadSession plans pages for the browser's viewport with the same
geometry the converter uses, then runs the real converter (`python -m vgn
--frames-only`) as a background subprocess that streams the exact panel frames into a
per-movie folder in one forward decode pass. Pages are composed in memory from those
frames as soon as they land. A far jump (slider) relaunches the pass at the target.
Finished, styled panels are kept on disk, so re-opening the same title is instant.

All image work (planning, fonts, styling, captions) comes from vgn.core, so a Read
page looks identical to the same page in a converted book. See docs/READER.md.

SPDX-License-Identifier: MIT
"""
import hashlib
import io
import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

# --------------------------------------------------------------------------- #
# Tunables (safe defaults; the server may override PREFETCH/CACHE/TTL via init)
# --------------------------------------------------------------------------- #
PREFETCH_AHEAD = 40         # pages rendered ahead of the reader, in the travel direction.
                            # Read-ahead only runs while you're NOT mid-flip (it yields to a
                            # flip instantly), so this can be deep without slowing page turns.
PREFETCH_BEHIND = 6         # pages kept warm behind the reader (flip-back / re-entry)
CACHE_PAGES = 128           # LRU page cache size — MUST exceed AHEAD+BEHIND or the window
                            # evicts itself before the reader arrives (~128*150KB≈19MB)
PREFETCH_WORKERS = 4        # per-session read-ahead threads (set from `workers` in init);
                            # total concurrent decodes are still capped by _GRAB_SEM
SESSION_TTL = 20 * 60       # seconds of inactivity before a session is reaped
VIEWPORT_QUANTUM = 40       # round the device viewport to this many px before re-planning
DEVICE_CAP_W = 1080         # cap decode width  (device px) to bound per-frame decode cost
DEVICE_CAP_H = 1920         # cap decode height (device px); aspect-preserving, so rows are unchanged
JPEG_QUALITY = 78           # page encode quality for LAN delivery
PAGE_SHORT_WAIT = 2.5       # a page request waits at most this long for the in-order pass to
                            # deliver, then returns 202 (not-ready) so the client shows a spinner
SETTLE_SECS = 1.0           # cursor must sit still this long before a far jump relaunches there
JUMP_MARGIN = 12            # pages: a settled cursor more than this beyond the frontier (or in a
                            # gap behind the pass) triggers ONE relaunch there, via the supervisor,
                            # never from a page request (that caused a relaunch storm)
JUMP_LEAD = 3              # on a jump, start the convert this many pages BEFORE the target so the
                            # seek has margin and the landing page isn't at the extraction edge

# Planning constants mirrored from the CLI defaults, so Read == Convert output.
_OFFSET = 1.5
_INTERVAL = 5.0
_FONT_SCALE = 0.06

# Per-mode look, mirroring DEVICE_PRESETS in vgn.core.
_MODES = {
    "phone":  {"style": "none", "grey_gamma": 1.0, "cap_mode": "outline",
               "bar_opacity": 160, "bg": (255, 255, 255)},
    "kindle": {"style": "grey", "grey_gamma": 1.5, "cap_mode": "outline",
               "bar_opacity": 195, "bg": (255, 255, 255)},
}


# --------------------------------------------------------------------------- #
# vgn.core import (in-process)
# --------------------------------------------------------------------------- #
class ReaderUnavailable(RuntimeError):
    """Raised when reading can't start (engine missing, no usable subtitles, ...)."""


def _nonempty(path):
    try:
        return os.path.getsize(path) > 64
    except OSError:
        return False


def _hash(s):
    return hashlib.sha1((s or "").encode("utf-8", "replace")).hexdigest()[:12]


def _safe(s):
    return "".join(c if (c.isalnum() or c in "-._") else "_" for c in str(s))[:80]


def load_vgn():
    """The pipeline module (planning, fonts, styling). Raises ReaderUnavailable."""
    try:
        from .. import core
        return core
    except Exception as e:                        # noqa
        raise ReaderUnavailable(f"Reading engine unavailable: {e}")


# --------------------------------------------------------------------------- #
# Global decode governor (shared across all sessions). Per-session prefetch
# workers below do the scheduling; this only caps concurrent decodes.
# --------------------------------------------------------------------------- #
_GRAB_SEM = None                 # bounds simultaneous ffmpeg decodes (CPU guard)
_TILE_POOL = None                # shared pool for parallel foreground panel decode
_SESSIONS = {}
_SESSIONS_LOCK = threading.Lock()
_HWACCEL = "none"
_SEEK_TIMEOUT = 20.0
_WORKERS = 2
_RUNNER = None                   # argv prefix that runs the converter (python -m vgn)
_ENV = None                      # environment for the converter subprocess
_SUB_LANGS = ["en"]              # preferred embedded subtitle languages
_OUTDIR = None                   # base output dir (vgn_output) for per-movie frame folders
_LOG = None
_REAPER_STARTED = False

# Kept frame folders accumulate; policy: purge orphans at startup, then when a session
# starts mark every other movie's folder stale, and delete the marked set when a session
# ends (so deletion never delays opening, and reopening the same movie keeps its frames).
_CLEAN_LOCK = threading.Lock()
_ACTIVE_DIRS = set()             # folders of live sessions (never delete these)
_MARKED_STALE = set()            # folders to delete at the next session end


def _list_read_dirs():
    try:
        return [os.path.join(_OUTDIR, d) for d in os.listdir(_OUTDIR)
                if d.startswith("read_") and os.path.isdir(os.path.join(_OUTDIR, d))]
    except OSError:
        return []


def _startup_purge():
    """Delete every read_* folder left over from a previous run (orphans from a hard
    kill). Runs once at init, before any session exists."""
    for d in _list_read_dirs():
        shutil.rmtree(d, ignore_errors=True)
        _log("info", "reader: purged stale frame folder %s", os.path.basename(d))


def _session_started(sess_dir):
    """Register a live session and mark every OTHER movie's folder for deletion."""
    with _CLEAN_LOCK:
        _ACTIVE_DIRS.add(sess_dir)
        for d in _list_read_dirs():
            if d != sess_dir and d not in _ACTIVE_DIRS:
                _MARKED_STALE.add(d)


def _session_ended(sess_dir):
    """Unregister a session and delete the folders marked when sessions started —
    except any that are still (or newly) active. Deletion happens here, off the open path."""
    with _CLEAN_LOCK:
        _ACTIVE_DIRS.discard(sess_dir)
        victims = [d for d in _MARKED_STALE if d not in _ACTIVE_DIRS]
        _MARKED_STALE.difference_update(victims)
    for d in victims:
        shutil.rmtree(d, ignore_errors=True)
        _log("info", "reader: deleted stale frame folder %s", os.path.basename(d))


def init(*, workers: int = 2, hwaccel: str = "none", seek_timeout: float = 20.0,
         logger=None, ffmpeg_dir: str = "", prefetch_ahead: int = PREFETCH_AHEAD,
         cache_pages: int = CACHE_PAGES, session_ttl: int = SESSION_TTL,
         runner=None, env=None, output_dir: str = None, sub_lang: str = "en"):
    """Configure the engine once at server startup. `ffmpeg_dir` (if given) is
    prepended to this process's PATH so in-process probes can find ffmpeg. `runner`
    is the argv prefix that runs the converter (default: this Python, -m vgn) and
    `env` its environment; `output_dir` holds the per-movie frame folders."""
    global _GRAB_SEM, _TILE_POOL, _HWACCEL, _SEEK_TIMEOUT, _LOG, _WORKERS, _RUNNER, _OUTDIR
    global _ENV, _SUB_LANGS
    global PREFETCH_AHEAD, CACHE_PAGES, SESSION_TTL, PREFETCH_WORKERS, _REAPER_STARTED
    load_vgn()                                    # fail fast if the engine can't import
    n = max(2, int(workers))
    _GRAB_SEM = threading.Semaphore(n)
    _TILE_POOL = ThreadPoolExecutor(max_workers=n, thread_name_prefix="vgn-tile")
    _HWACCEL = hwaccel or "none"
    _SEEK_TIMEOUT = float(seek_timeout or 20.0)
    _WORKERS = n
    _RUNNER = list(runner or [__import__("sys").executable, "-m", "vgn"])
    _ENV = env
    _SUB_LANGS = [l.strip() for l in (sub_lang or "en").split(",") if l.strip()] or ["en"]
    _OUTDIR = output_dir or os.path.join(os.getcwd(), "vgn_output")
    _LOG = logger
    PREFETCH_AHEAD = int(prefetch_ahead)
    PREFETCH_WORKERS = n
    CACHE_PAGES = max(int(cache_pages), PREFETCH_AHEAD + PREFETCH_BEHIND + 8)
    SESSION_TTL = int(session_ttl)
    if ffmpeg_dir:                                # make ffmpeg visible to child + in-process
        os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")
    try:
        os.makedirs(_OUTDIR, exist_ok=True)
        _startup_purge()
    except Exception as e:                        # noqa
        _log("warning", "reader: startup purge skipped: %s", e)
    if not _REAPER_STARTED:
        threading.Thread(target=_reaper_loop, daemon=True).start()
        _REAPER_STARTED = True


def _log(level, msg, *a):
    if _LOG:
        getattr(_LOG, level, _LOG.info)(msg, *a)


# --------------------------------------------------------------------------- #
# Subtitle resolution (cached per video) — reuses vgn.core's extraction
# --------------------------------------------------------------------------- #
_SUB_CACHE = {}                  # video_path -> srt_path
_SUB_LOCK = threading.Lock()


def _resolve_cues(vgn, video_path: str, sidecar_finder):
    """Return List[Cue] for a video. Prefers a sidecar .srt (via the server's
    finder), else extracts an embedded TEXT track once and caches it. Raises
    ReaderUnavailable with a friendly message when only image subs exist."""
    with _SUB_LOCK:
        srt = _SUB_CACHE.get(video_path)
    if srt and os.path.isfile(srt):
        return vgn.parse_srt(srt)

    srt = sidecar_finder(video_path) if sidecar_finder else None
    if not (srt and os.path.isfile(srt)):
        streams = vgn.probe_subtitle_streams(video_path)
        if not streams:
            raise ReaderUnavailable(
                "No text subtitles found for this title. Reading needs a text track; "
                "add a matching .srt next to the video, or pick another item.")
        chosen = vgn.select_subtitle_stream(streams, _SUB_LANGS, None)
        if not chosen:
            raise ReaderUnavailable(
                "Couldn't pick a subtitle track automatically (image-based PGS/VobSub "
                "need OCR). Add a text .srt beside the video and try again.")
        # Cache the extracted track in the output dir (never write into media folders).
        cache_dir = os.path.join(_OUTDIR or ".", "_subs")
        os.makedirs(cache_dir, exist_ok=True)
        srt = os.path.join(cache_dir, f"{_hash(video_path)}.{_safe(chosen['lang'])}.srt")
        vgn.extract_subtitle(video_path, chosen["index"], srt)

    with _SUB_LOCK:
        _SUB_CACHE[video_path] = srt
    return vgn.parse_srt(srt)


# --------------------------------------------------------------------------- #
# Viewport -> geometry (rows, frame size, gutters, font) using vgn's fit engine
# --------------------------------------------------------------------------- #
def _plan_geometry(vgn, aspect, css_w, css_h, dpr):
    """Turn a browser viewport into the same geometry the converter uses.

    Device px = CSS x DPR, scaled down by ONE aspect-preserving factor if it
    exceeds the decode caps (keeps rows unchanged — they're ratio-driven — while
    bounding per-frame decode cost). Returns (rows, frame_w, frame_h, gx, gy, font)."""
    dev_w = max(1, round(css_w * dpr))
    dev_h = max(1, round(css_h * dpr))
    factor = min(1.0, DEVICE_CAP_W / dev_w, DEVICE_CAP_H / dev_h)
    sw = max(2, int(dev_w * factor))
    sh = max(2, int(dev_h * factor))
    gfloor = max(6, round(sw * 0.015))                       # 1.5% short-edge gutter
    rows, frame_w, gx, gy = vgn.fit_panels_portrait(aspect, sw, sh, gfloor)
    frame_h = frame_w / aspect
    font = vgn._load_font(None, max(12, int(frame_w * _FONT_SCALE)))
    return rows, frame_w, frame_h, gx, gy, font


def _quantize_view(css_w, css_h, dpr):
    q = VIEWPORT_QUANTUM
    return (max(q, round(css_w * dpr / q) * q),
            max(q, round(css_h * dpr / q) * q))


# --------------------------------------------------------------------------- #
# ReadSession
# --------------------------------------------------------------------------- #
class ReadSession:
    def __init__(self, vgn, sid, video_path, title, mode, cues):
        self.vgn = vgn
        self.sid = sid
        self.video = video_path
        self.title = title
        self.mode = mode if mode in _MODES else "phone"
        self.look = _MODES[self.mode]
        self.cues = cues
        self.aspect, _w, _h = vgn.probe_video_info(video_path)
        self.duration = vgn.probe_duration(video_path)

        # Short-hold lock: guards plan/cache/cursor/bookkeeping ONLY. Never held during
        # a decode, an encode, or a wait — so it can't be the thing that stalls a flip.
        self.slock = threading.Lock()
        self._view_key = None
        self._gen = 0
        self.plan = []
        self.rows = 1
        self.frame_w = self.frame_h = 0
        self.gx = self.gy = 6
        self.font = None
        self.pages = 0

        self.cache = {}                           # page_no -> composed jpeg bytes (LRU)
        self._lru = []
        self.cursor = 0
        self.direction = 1
        self._cursor_ts = time.time()             # when the cursor last moved (settle timer)
        self.last_access = time.time()
        self._alive = True
        self._workers = []
        self._wake = threading.Event()
        # We literally run the converter and consume the panel frames it writes.
        self.srt = None
        self.device = self.mode
        self.movie_key = None                     # stable id (Plex ratingKey) for the folder
        self._started = False
        self._proc = None                         # the convert subprocess
        self._convlog = None
        self._sess_dir = None                     # <output>/read_<key>_<W>x<rows>
        self._frames_dir = None                   # <sess>/read_frames  (panel_XXXXX.jpg)
        self._raw_dir = None                      # <frames>/_raw       (f_XXXXXX.png, transient)
        self._fps = 0.0
        self._raw_k_of_gidx = {}                  # panel pos -> raw seq index, RELATIVE to the
                                                  # current convert's --start (see _launch_convert)
        self._gidx_of_k = {}                      # reverse of the above, for the promotion sweep
        self._sweep_k = 0                         # next raw seq index the sweep will promote
        self._extract_start_page = 0              # page the current convert began extracting at
        self._frontier = -1                       # highest contiguous ready page from that start
        self._relaunch_lock = threading.Lock()    # serialise far-jump relaunches
        self._active_dir = None                   # this session's registered folder
        self._watcher = None

    # -- planning ----------------------------------------------------------- #
    def set_viewport(self, css_w, css_h, dpr):
        """(Re)build the plan for a viewport and, if it changed, relaunch the convert
        that produces this geometry's frames. Returns True if the plan changed."""
        vk = _quantize_view(css_w, css_h, dpr)
        with self.slock:
            if vk == self._view_key and self.plan:
                return False
            rows, fw, fh, gx, gy, font = _plan_geometry(
                self.vgn, self.aspect, css_w, css_h, dpr)
            plan = self.vgn.build_plan(self.cues, self.duration, _OFFSET, _INTERVAL,
                                       font, int(fw), fh)
            self._view_key = vk
            self._gen += 1
            self.rows, self.frame_w, self.frame_h = rows, int(fw), fh
            self.gx, self.gy, self.font = gx, gy, font
            self.plan = plan
            self.pages = max(1, -(-len(plan) // rows))        # ceil
            self.cursor = min(self.cursor, self.pages - 1)
            self.cache.clear(); self._lru.clear()
            fps, _cfr = self.vgn.probe_fps(self.video)
            self._fps = fps or 24.0               # raw-frame mapping is built per convert launch
            self._raw_k_of_gidx = {}
            _log("info", "read %s: plan %d panels, %d rows/page, %d pages (view %s)",
                 self.sid, len(plan), rows, self.pages, vk)
        if self._started:                                     # rotate/resize -> new geometry/folder
            self._kill_convert()
            self._begin_extraction()
        self._wake.set()
        return True

    # -- page composition (from convert's on-disk frames) ------------------- #
    def _compose(self, tiles):
        """In-memory version of vgn.compose_pages for a single cols=1 page: stack
        `tiles` with the session gutters on the mode's background. Returns a PIL RGB
        image. (The converter writes JPEGs to disk; we keep it in RAM for speed.)"""
        from PIL import Image
        v, bg = self.vgn, self.look["bg"]
        cell_w, cell_h = tiles[0].size
        rows = self.rows
        page_w = cell_w + 2 * self.gx
        page_h = rows * cell_h + (rows + 1) * self.gy
        page = Image.new("RGB", (page_w, page_h), bg)
        for i, t in enumerate(tiles):
            tile = v._letterbox(t.convert("RGB"), cell_w, cell_h, bg)
            page.paste(tile, (self.gx, self.gy + i * (cell_h + self.gy)))
        return page

    def get_page(self, n):
        """Serve page n from the frames the convert writes to disk. NEVER relaunches — a
        page request only reads/waits. Returns (jpeg_bytes, ready): ready=False means the
        page isn't available yet (client shows a spinner and retries). The debounced
        supervisor decides jumps from where the cursor SETTLES, so a burst of requests
        (prefetch, slider scrub) can't start a relaunch storm."""
        n = max(0, min(n, self.pages - 1))
        self.last_access = time.time()
        with self.slock:
            if n != self.cursor:
                self.direction = 1 if n > self.cursor else -1
                self.cursor = n
                self._cursor_ts = time.time()     # reset the settle timer on any move
            hit = self.cache.get(n)
            if hit is not None:
                self._touch(n)
                return hit, True
        self._wake.set()                          # nudge the frontier watcher
        # A far page (a genuine jump) won't be ready soon -> return 202 at once so the client
        # shows a spinner and the supervisor (not this request) relaunches once the cursor
        # settles. A page near the current pass waits briefly instead.
        near = (self._extract_start_page - JUMP_MARGIN) <= n <= (self._frontier + JUMP_MARGIN)
        if not near and not self._frames_on_disk(n):
            return self._placeholder(), False
        deadline = time.time() + PAGE_SHORT_WAIT   # near the frontier: wait briefly for the pass
        while self._alive and time.time() < deadline:
            tiles = self._tiles_for_page(n)
            if tiles is not None:
                buf = io.BytesIO()
                self._compose(tiles).save(buf, "JPEG", quality=JPEG_QUALITY)
                data = buf.getvalue()
                with self.slock:
                    self._store(n, data)
                    if n > self._frontier:
                        self._frontier = n
                return data, True
            time.sleep(0.08)
        return self._placeholder(), False         # not ready yet -> 202; supervisor may relaunch

    def _tiles_for_page(self, page):
        """Return the page's styled tiles from convert's on-disk frames, or None if
        they aren't all there yet."""
        from PIL import Image
        with self.slock:
            rows = self.rows
            gidxs = list(range(page * rows, min((page + 1) * rows, len(self.plan))))
            panels = [self.plan[g] for g in gidxs]
            frames_dir, raw_dir = self._frames_dir, self._raw_dir
        if not gidxs:
            return None
        tiles = []
        for g, p in zip(gidxs, panels):
            fin = os.path.join(frames_dir, f"panel_{p.index:05d}.jpg") if frames_dir else None
            if fin and _nonempty(fin):                       # finished, already styled by convert
                try:
                    with Image.open(fin) as im:
                        tiles.append(im.convert("RGB"))
                    continue
                except Exception:                            # noqa — mid-write; try raw / retry
                    pass
            k = self._raw_k_of_gidx.get(g)                   # raw frame during the batched decode
            raw = os.path.join(raw_dir, f"f_{k + 1:06d}.png") if (raw_dir and k is not None) else None
            if raw and _nonempty(raw):
                try:
                    with Image.open(raw) as im:
                        rimg = im.convert("RGB")
                    t = self._style(p, rimg)
                    self._persist_panel(fin, t)              # promote raw->finished (survives relaunch)
                    tiles.append(t)
                    continue
                except Exception:                            # noqa
                    pass
            return None                                      # this panel not ready yet
        return tiles

    def _style(self, p, rimg):
        """Apply the mode's look + caption to a raw frame — the one place styling happens, so
        the on-view path and the background promotion sweep can't drift from each other."""
        t = self.vgn.apply_style(rimg, self.look["style"], self.look["grey_gamma"])
        if p.text:
            t = self.vgn.draw_caption(t, p.text, self.font,
                                      self.look["cap_mode"], self.look["bar_opacity"])
        return t

    @staticmethod
    def _persist_panel(fin, tile):
        """Write a styled panel to its finished panel_*.jpg (atomically) so it outlives the
        next convert's _raw wipe. This is what makes viewed pages durable across jumps."""
        if not fin or _nonempty(fin):
            return
        try:
            tmp = fin + f".{os.getpid()}.tmp"
            tile.save(tmp, "JPEG", quality=90)
            os.replace(tmp, fin)                             # atomic; convert may also write it later
        except Exception:                                   # noqa — best-effort durability
            try:
                os.remove(tmp)
            except OSError:
                pass

    # -- the actual convert subprocess(es) ---------------------------------- #
    def start(self):
        self._started = True
        self._begin_extraction()
        threading.Thread(target=self._supervise, daemon=True,
                        name=f"vgn-sup-{self.sid[:4]}").start()
        threading.Thread(target=self._sweep_loop, daemon=True,
                        name=f"vgn-sweep-{self.sid[:4]}").start()

    def _sweep_loop(self):
        """Promote raw frames to durable finished panel_*.jpg AS THEY APPEAR — not only when a
        page is viewed — so a decode is never thrown away by a later _raw wipe (jump/relaunch).
        Walks the current convert's raw sequence in order; on a relaunch the map is replaced and
        it restarts. Styling only (no decode), so it's cheap next to the convert."""
        from PIL import Image
        while self._alive:
            with self.slock:
                rd, fd, gok, nk = self._raw_dir, self._frames_dir, self._gidx_of_k, self._sweep_k
            if not (rd and fd and gok):
                time.sleep(0.4); continue
            kmax = max(gok) + 1
            did = 0
            while self._alive and nk < kmax:
                if not _nonempty(os.path.join(rd, f"f_{nk + 1:06d}.png")):
                    break                                    # not decoded yet -> wait
                for g in gok.get(nk, ()):
                    if g >= len(self.plan):                  # plan shrank under a re-plan
                        continue
                    p = self.plan[g]
                    fin = os.path.join(fd, f"panel_{p.index:05d}.jpg")
                    if _nonempty(fin):
                        continue
                    try:
                        with Image.open(os.path.join(rd, f"f_{nk + 1:06d}.png")) as im:
                            self._persist_panel(fin, self._style(p, im.convert("RGB")))
                        did += 1
                    except Exception:                        # noqa — best-effort
                        pass
                nk += 1
                if did and did % 6 == 0:
                    time.sleep(0.01)                         # be gentle on the CPU
            with self.slock:
                if gok is self._gidx_of_k:                   # not relaunched under us
                    self._sweep_k = nk
            time.sleep(0.05 if did else 0.4)

    def _supervise(self):
        """The ONLY place a far jump relaunches. Waits for the cursor to sit still
        (SETTLE_SECS) far from the frontier, then relaunches the convert there exactly
        once. A page request never relaunches, so prefetch/scrub bursts can't thrash."""
        while self._alive:
            time.sleep(0.2)
            with self.slock:
                cur, ts, front, start = (self.cursor, self._cursor_ts,
                                         self._frontier, self._extract_start_page)
            if time.time() - ts < SETTLE_SECS:            # still moving — wait for it to land
                continue
            if self._frames_on_disk(cur):                 # already have it
                continue
            dead = self._proc is None or self._proc.poll() is not None
            # "near" = anywhere the current pass covers or will soon reach. Only a cursor well
            # OUTSIDE this band is a real jump; a 1-page nudge near the start must not relaunch.
            near = (start - JUMP_MARGIN) <= cur <= (front + JUMP_MARGIN)
            if near and not dead:
                continue
            if start == cur and not dead:                 # already extracting from here
                continue
            self._relaunch_at(cur)

    def _compute_sess_dir(self):
        key = self.movie_key or _hash(self.video)
        name = f"read_{_safe(key)}_{self.frame_w}x{self.rows}"    # movie + geometry identity
        self._sess_dir = os.path.join(_OUTDIR or ".", name)
        self._frames_dir = os.path.join(self._sess_dir, "read_frames")
        self._raw_dir = os.path.join(self._frames_dir, "_raw")

    def _begin_extraction(self):
        """Point at this movie+geometry's folder (reusing it if it exists) and launch a
        convert only for what's missing — nothing if it's already fully extracted."""
        with _CLEAN_LOCK:
            if self._active_dir:                                 # rotated: drop old registration
                _ACTIVE_DIRS.discard(self._active_dir)
        self._compute_sess_dir()
        os.makedirs(self._frames_dir, exist_ok=True)
        self._active_dir = self._sess_dir
        _session_started(self._sess_dir)                         # register + mark other movies stale
        start_page = self._lowest_missing_page()
        if start_page is None:                                   # whole movie already on disk
            self._extract_start_page = 0
            self._frontier = self.pages - 1
            self._proc = None
            _log("info", "read %s: reuse %s (all %d pages on disk, no convert)",
                 self.sid, os.path.basename(self._sess_dir), self.pages)
        else:
            self._launch_convert(start_page)
        self._ensure_watcher()

    def _launch_convert(self, start_page):
        """Run the converter for THIS geometry, forward from `start_page`
        (--start keeps global panel indices now, so files land aligned in one folder).
        Same knobs the reader fed build_plan; --keep-frames retains them; same .srt =
        identical cues; convert.log captures failures."""
        out_base = os.path.join(self._sess_dir, "read")
        os.makedirs(self._frames_dir, exist_ok=True)
        # Drop the previous convert's _raw NOW (synchronously). Raw files are numbered per run
        # (f_000001 = this run's first panel), so leaving stale ones lets the reader pair an old
        # early frame with a new page's caption during the seconds before the new convert wipes
        # them — the "text from p300, image from the start" bug. Finished panel_*.jpg are kept.
        shutil.rmtree(self._raw_dir, ignore_errors=True)
        cmd = list(_RUNNER) + ["--video", self.video, "-o", out_base, "--frames-only",
               "--device", self.device, "--width", str(self.frame_w),
               "--rows", str(self.rows), "--cols", "1",
               "--offset", str(_OFFSET), "--interval", str(_INTERVAL),
               "--font-scale", str(_FONT_SCALE), "--caption-bg", self.look["cap_mode"],
               "--hwaccel", _HWACCEL, "--workers", str(_WORKERS),
               "--seek-timeout", str(_SEEK_TIMEOUT), "--quiet"]
        fps = self._fps or 24.0
        start_val = 0.0
        if start_page > 0:                                       # forward-only from the jump
            ts = self.plan[start_page * self.rows].time
            start_val = round(max(0.0, ts - 0.05), 3)           # exactly what --start receives
            cmd += ["--start", f"{start_val:.3f}"]
        if self.srt:
            cmd += ["--subtitles", self.srt]
        self._extract_start_page = start_page
        self._frontier = start_page - 1
        # The convert extracts exactly the panels with time >= start_val and numbers its raw
        # frames f_000001.. by their (sorted, unique) frame numbers. Build the reader's mapping
        # from the SAME filter and the SAME frame numbers, keyed by GLOBAL index — so the two
        # can't disagree. (The old mapping used the page-boundary slice, which the 50 ms window
        # could shift by one panel, making a jump land off-by-one and spin.)
        sel = [(g, p) for g, p in enumerate(self.plan) if p.time >= start_val]
        sfn = {g: max(0, int(round(p.time * fps))) for g, p in sel}
        order = {fn: i for i, fn in enumerate(sorted(set(sfn.values())))}
        self._raw_k_of_gidx = {g: order[sfn[g]] for g in sfn}
        gok = {}                                             # reverse map for the promotion sweep
        for g, k in self._raw_k_of_gidx.items():
            gok.setdefault(k, []).append(g)
        with self.slock:
            self._gidx_of_k = gok
            self._sweep_k = 0                                # restart the sweep for this run
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        try:
            self._convlog = open(os.path.join(self._sess_dir, "convert.log"), "a",
                                 encoding="utf-8", errors="replace")
            self._convlog.write("\nCMD: " + subprocess.list2cmdline(cmd) + "\n")
            self._convlog.flush()
            self._proc = subprocess.Popen(cmd, stdout=self._convlog,
                                          stderr=subprocess.STDOUT, env=_ENV, **kw)
            _log("info", "read %s: convert from page %d (%s, hwaccel=%s)",
                 self.sid, start_page, os.path.basename(self._sess_dir), _HWACCEL)
        except Exception as e:                                   # noqa
            _log("warning", "read %s: failed to launch convert: %s", self.sid, e)
            self._proc = None

    def _relaunch_at(self, page):
        """Far jump: cancel the current pass and start a new forward-only one a few pages
        BEFORE `page` (JUMP_LEAD), so the seek has margin and the target sits solidly inside
        the extracted range rather than right at the seek edge."""
        start = max(0, page - JUMP_LEAD)
        with self._relaunch_lock:
            if (self._extract_start_page == start and self._proc is not None
                    and self._proc.poll() is None):
                return                                           # already extracting from here
            _log("info", "read %s: far jump -> relaunch convert at page %d (from %d)",
                 self.sid, page, start)
            self._kill_convert()
            self._launch_convert(start)

    def _lowest_missing_page(self):
        for pg in range(self.pages):
            if not self._frames_on_disk(pg):
                return pg
        return None

    def _frames_on_disk(self, page):
        """True if every panel of `page` is servable from disk — finished panel_*.jpg or,
        during the pass, its raw frame."""
        rows = self.rows
        gidxs = range(page * rows, min((page + 1) * rows, len(self.plan)))
        fd, rd = self._frames_dir, self._raw_dir
        if not fd:
            return False
        for g in gidxs:
            idx = self.plan[g].index
            if _nonempty(os.path.join(fd, f"panel_{idx:05d}.jpg")):
                continue
            k = self._raw_k_of_gidx.get(g)
            if k is not None and rd and _nonempty(os.path.join(rd, f"f_{k + 1:06d}.png")):
                continue
            return False
        return True

    def _ensure_watcher(self):
        if getattr(self, "_watcher", None) and self._watcher.is_alive():
            return
        self._watcher = threading.Thread(target=self._watch_frontier, daemon=True,
                                         name=f"vgn-front-{self.sid[:4]}")
        self._watcher.start()

    def _watch_frontier(self):
        """Advance the contiguous ready frontier so get_page can tell 'about to arrive'
        (wait) from 'far jump' (relaunch)."""
        while self._alive:
            nf = self._frontier
            while nf + 1 < self.pages and self._frames_on_disk(nf + 1):
                nf += 1
            if nf != self._frontier:
                self._frontier = nf
            self._wake.wait(timeout=0.4)
            self._wake.clear()

    def stop(self):
        self._alive = False
        self._wake.set()
        self._kill_convert()
        with _CLEAN_LOCK:
            self._active_dir = None
        _session_ended(self._sess_dir)            # keep OUR frames; delete folders marked stale
        self._sess_dir = None

    def _kill_convert(self):
        proc, self._proc = self._proc, None
        if proc and proc.poll() is None:
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   capture_output=True)
                else:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:                                    # noqa
                try:
                    proc.kill()
                except Exception:                                # noqa
                    pass
        try:
            if self._convlog:
                self._convlog.close()
        except Exception:                                        # noqa
            pass
        self._convlog = None

    def _placeholder(self):
        """A neutral page shown only if a frame genuinely isn't available in time."""
        if getattr(self, "_ph", None):
            return self._ph
        from PIL import Image
        w = max(160, self.frame_w or 320)
        h = max(120, int((self.frame_h or 180) * self.rows) + (self.rows + 1) * self.gy)
        buf = io.BytesIO()
        Image.new("RGB", (w, h), (18, 18, 22)).save(buf, "JPEG", quality=60)
        self._ph = buf.getvalue()
        return self._ph


    # -- cache -------------------------------------------------------------- #
    def _store(self, n, data):
        self.cache[n] = data
        self._touch(n)
        if len(self._lru) <= CACHE_PAGES:
            return
        lo = self.cursor - PREFETCH_BEHIND - 2           # protect the active window
        hi = self.cursor + PREFETCH_AHEAD + 2
        i = 0
        while len(self._lru) > CACHE_PAGES and i < len(self._lru):
            p = self._lru[i]
            if p < lo or p > hi:                          # evict oldest OUTSIDE the window
                self._lru.pop(i)
                self.cache.pop(p, None)
            else:
                i += 1
        while len(self._lru) > CACHE_PAGES:              # window bigger than cache (shouldn't happen)
            p = self._lru.pop(0)
            if p != self.cursor:
                self.cache.pop(p, None)
            else:
                self._lru.append(p)
                break

    def _touch(self, n):
        try:
            self._lru.remove(n)
        except ValueError:
            pass
        self._lru.append(n)


# --------------------------------------------------------------------------- #
# Public API used by the server routes
# --------------------------------------------------------------------------- #
def start_session(*, video_path, title, mode, css_w, css_h, dpr,
                  sidecar_finder=None, movie_key=None):
    """Build a session and its initial plan. Returns the ReadSession. Raises
    ReaderUnavailable on any engine/subtitle problem (caller maps to HTTP)."""
    vgn = load_vgn()
    cues = _resolve_cues(vgn, video_path, sidecar_finder)
    if not cues:
        raise ReaderUnavailable("The subtitle track has no readable cues.")
    sid = uuid.uuid4().hex[:12]
    sess = ReadSession(vgn, sid, video_path, title, mode, cues)
    sess.movie_key = str(movie_key) if movie_key else None
    with _SUB_LOCK:
        sess.srt = _SUB_CACHE.get(video_path)             # same .srt -> identical cues in convert
    sess.set_viewport(css_w, css_h, dpr)
    sess.start()                                          # launch the real convert subprocess
    with _SESSIONS_LOCK:
        _SESSIONS[sid] = sess
    _log("info", "read %s: started %r mode=%s (batch stream, hwaccel=%s)",
         sid, title, sess.mode, _HWACCEL)
    return sess


def get_session(sid):
    with _SESSIONS_LOCK:
        s = _SESSIONS.get(sid)
    if s:
        s.last_access = time.time()
    return s


def close_session(sid):
    with _SESSIONS_LOCK:
        s = _SESSIONS.pop(sid, None)
    if s:
        s.stop()                                          # let read-ahead workers exit


def _reaper_loop():
    while True:
        time.sleep(60)
        now = time.time()
        with _SESSIONS_LOCK:
            dead = [sid for sid, s in _SESSIONS.items()
                    if now - s.last_access > SESSION_TTL]
            reaped = [_SESSIONS.pop(sid) for sid in dead]
        for s in reaped:
            s.stop()                                      # release worker threads
        for sid in dead:
            _log("info", "read %s: reaped (idle)", sid)
