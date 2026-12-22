"""
vgn.server.app — a small LAN web app for driving vgn from a phone browser.

Run it on the machine that holds your videos (a Plex server, a NAS, a desktop). It
lists the library (Plex, or plain folders on disk), lets you pick a movie or episode,
then either

* **Convert** it with vgn into a PDF/EPUB you download over the local network, or
* **Read** it straight away, page by page, in the browser (see READER docs).

The video never leaves the server; only finished pages/files are sent.

    pip install "video2graphicnovel[server]"          # + "[plex]" for Plex
    vgn-server --media ~/Videos                        # folder library, no Plex
    vgn-server                                         # Plex on this machine

First run writes vgn_server_config.json with a random password and prints it.
Basic auth protects every route; see docs/SERVER.md before exposing it beyond a LAN.

SPDX-License-Identifier: MIT
"""
import argparse
import functools
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime

try:
    from flask import Flask, Response, jsonify, request, send_from_directory
except ImportError:                              # pragma: no cover
    sys.exit("The web app needs Flask:  pip install \"video2graphicnovel[server]\"")

from .. import __version__
from . import library as libmod

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
# Parent of the `vgn` package, put on PYTHONPATH for `python -m vgn` subprocesses so
# they work from a source checkout too (an installed package doesn't need it).
SRC_ROOT = os.path.dirname(os.path.dirname(PKG_DIR))

log = logging.getLogger("vgn.server")

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
CFG: dict = {}
CONFIG_PATH = ""
LIB: libmod.Library = None                       # set by configure()
_reader = None
_reader_err = None
_FF_DIR = None


def default_config(base_dir: str) -> dict:
    return {
        "library": "auto",                # "plex" | "folders" | "auto"
        "media_folders": [],              # folder library: ["D:/Movies", ...]
        "plex_url": "http://localhost:32400",
        "plex_token": "",                 # blank => auto-read (registry/Preferences.xml)
        "username": "admin",
        "password": secrets.token_urlsafe(9),
        "output_dir": os.path.join(base_dir, "vgn_output"),
        "keep": 3,                        # keep newest N conversions
        "host": "0.0.0.0",                # LAN-reachable; see SECURITY notes
        "port": 8080,
        "python_exe": "",                 # blank => the interpreter running the server
        "ffmpeg_dir": "",                 # folder with ffmpeg/ffprobe (if not on PATH)
        "hwaccel": "none",                # GPU decode: none | auto | qsv | d3d11va | cuda | vaapi
        "workers": 2,                     # parallel frame grabs (software HEVC: keep low)
        "seek_timeout": 60,               # seconds per grab before giving up
        "sub_lang": "en",                 # preferred embedded subtitle language(s), e.g. "es,en"
    }


def load_config(path: str) -> dict:
    base = os.path.dirname(os.path.abspath(path))
    defaults = default_config(base)
    created = False
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        for k, v in defaults.items():            # fill keys added in newer versions
            cfg.setdefault(k, v)
    else:
        cfg = defaults
        os.makedirs(base, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        created = True
    for k in ("plex_url", "plex_token", "username", "password", "output_dir"):
        v = os.environ.get("VGN_" + k.upper())   # env overrides (handy for one-offs)
        if v:
            cfg[k] = v
    cfg["_created"] = created
    return cfg


def resolve_ffmpeg():
    """Locate ffmpeg/ffprobe. Returns "" (on PATH), a directory, or None (not found)."""
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return ""
    exe = ".exe" if os.name == "nt" else ""
    here = os.path.dirname(CONFIG_PATH) if CONFIG_PATH else os.getcwd()
    cand = []
    if CFG.get("ffmpeg_dir"):
        cand.append(CFG["ffmpeg_dir"])
    cand += [
        os.path.join(here, "ffmpeg", "bin"), os.path.join(here, "ffmpeg"),
        r"C:\ffmpeg\bin",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Links"),
        os.path.join(os.environ.get("USERPROFILE", ""), "scoop", "shims"),
        r"C:\ProgramData\chocolatey\bin",
        "/opt/homebrew/bin", "/usr/local/bin",
    ]
    for d in cand:
        if d and os.path.isfile(os.path.join(d, "ffmpeg" + exe)) \
                and os.path.isfile(os.path.join(d, "ffprobe" + exe)):
            return d
    return None


def vgn_command() -> list:
    """argv prefix that runs the converter: <python> -m vgn."""
    return [CFG["python_exe"], "-m", "vgn"]


def child_env() -> dict:
    env = os.environ.copy()
    if _FF_DIR:
        env["PATH"] = _FF_DIR + os.pathsep + env.get("PATH", "")
    env["PYTHONPATH"] = SRC_ROOT + (os.pathsep + env["PYTHONPATH"]
                                    if env.get("PYTHONPATH") else "")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def configure(config_path: str = None, overrides: dict = None, *,
              log_to_file: bool = True) -> dict:
    """Load config, set up logging, the library backend and the reader. Returns CFG."""
    global CFG, CONFIG_PATH, LIB, _reader, _reader_err, _FF_DIR
    CONFIG_PATH = os.path.abspath(config_path or os.environ.get("VGN_CONFIG")
                                  or "vgn_server_config.json")
    CFG = load_config(CONFIG_PATH)
    for k, v in (overrides or {}).items():
        if v is not None:
            CFG[k] = v
    py = CFG.get("python_exe") or ""
    if not (py and os.path.isfile(py)):
        py = sys.executable or shutil.which("python3") or shutil.which("python") or "python"
    CFG["python_exe"] = py
    os.makedirs(CFG["output_dir"], exist_ok=True)

    if not log.handlers:
        handlers = [logging.StreamHandler(sys.stdout)]
        if log_to_file:
            handlers.append(logging.FileHandler(
                os.path.join(os.path.dirname(CONFIG_PATH), "vgn_server.log"),
                encoding="utf-8"))
        fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s")
        for h in handlers:
            h.setFormatter(fmt)
            log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False

    _FF_DIR = resolve_ffmpeg()
    if _FF_DIR == "":
        log.info("ffmpeg/ffprobe: found on PATH")
    elif _FF_DIR:
        log.info("ffmpeg/ffprobe: found in %s", _FF_DIR)
    else:
        log.warning("ffmpeg/ffprobe NOT FOUND. Conversions will fail until you install "
                    "ffmpeg and add it to PATH, or set \"ffmpeg_dir\" in %s.", CONFIG_PATH)

    LIB = libmod.make_library(CFG, log=log)
    log.info("library: %s", LIB.describe())

    # Reading engine. Guarded so Convert (a subprocess) keeps working even if the
    # reader can't load in this interpreter.
    _reader, _reader_err = None, None
    try:
        from . import reader as _r
        _r.init(workers=int(CFG.get("workers", 2)),
                hwaccel=str(CFG.get("hwaccel", "none")),
                seek_timeout=float(CFG.get("seek_timeout", 20)),
                logger=log, ffmpeg_dir=(_FF_DIR or ""),
                runner=vgn_command(), env=child_env(),
                output_dir=CFG.get("output_dir"),
                sub_lang=str(CFG.get("sub_lang") or "en"))
        _reader = _r
        log.info("reader engine ready")
    except Exception as e:                       # noqa
        _reader_err = f"Reader unavailable: {e}"
        log.warning("reader disabled: %s", _reader_err)
    return CFG


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #
JOBS = {}
JOBS_LOCK = threading.Lock()
_FRAMES_RE = re.compile(r"frames:\s+(\d+)/(\d+)")
DEVICES = ("phone", "kindle")


def _sanitize(name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9 ._-]+", "_", name).strip().strip(".")
    return (name or "output")[:120]


def _job_meta_path(folder: str) -> str:
    return os.path.join(folder, "job.json")


def _write_job_json(job_id: str, job: dict):
    """Mark a folder as a completed conversion (lists it after a restart too)."""
    try:
        with open(_job_meta_path(job["folder"]), "w", encoding="utf-8") as fh:
            json.dump({"id": job_id, "title": job["title"],
                       "device": job.get("device", ""), "files": job["files"],
                       "finished": time.time()}, fh)
    except OSError:
        pass


def _job_dirs():
    try:
        return [os.path.join(CFG["output_dir"], d) for d in os.listdir(CFG["output_dir"])]
    except OSError:
        return []


def rotate_outputs(keep: int):
    """Keep the newest `keep` completed conversions; in-progress folders are kept."""
    done = [d for d in _job_dirs()
            if os.path.isdir(d) and os.path.isfile(_job_meta_path(d))]
    done.sort(key=lambda d: os.path.getmtime(d), reverse=True)
    for d in done[keep:]:
        shutil.rmtree(d, ignore_errors=True)


def scan_completed():
    """Completed conversions found on disk (durable across restarts)."""
    out = []
    for fp in _job_dirs():
        meta_path = _job_meta_path(fp)
        if not (os.path.isdir(fp) and os.path.isfile(meta_path)):
            continue
        try:
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh)
        except Exception:                        # noqa
            continue
        files = sorted(f for f in os.listdir(fp) if f.lower().endswith((".pdf", ".epub")))
        out.append({"id": meta.get("id", os.path.basename(fp)),
                    "title": meta.get("title", os.path.basename(fp)),
                    "state": "done", "phase": "Done", "progress": 100,
                    "files": files, "error": "",
                    "when": meta.get("finished", os.path.getmtime(fp)), "folder": fp})
    return out


def folder_for_job(job_id: str):
    with JOBS_LOCK:
        if job_id in JOBS:
            return JOBS[job_id]["folder"]
    for j in scan_completed():
        if j["id"] == job_id:
            return j["folder"]
    return None


def kill_tree(proc, sig=None):
    """Kill a child AND its ffmpeg children (Windows won't cascade on its own)."""
    if not proc:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True)
        else:
            import signal
            os.killpg(os.getpgid(proc.pid), sig or signal.SIGKILL)
    except Exception:                            # noqa
        try:
            proc.kill()
        except Exception:                        # noqa
            pass


def new_process_group_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def find_sidecar_sub(video_path: str):
    """A text .srt next to the video sharing its base name, preferring English/SDH,
    then 'und', then any. Returns a path or None."""
    d = os.path.dirname(video_path)
    stem = os.path.splitext(os.path.basename(video_path))[0].lower()
    try:
        entries = os.listdir(d)
    except OSError:
        return None
    cands = [f for f in entries if f.lower().endswith(".srt") and f.lower().startswith(stem)]
    if not cands:
        return None

    def score(f):
        low = f.lower()
        is_en = bool(re.search(r"[.\-_ ](en|eng|english)[.\-_ ]", low)) \
            or low.endswith((".en.srt", ".eng.srt"))
        is_und = ".und." in low or low.endswith(".und.srt")
        lang = 0 if is_en else (1 if is_und else 2)
        sdh = 0 if ("sdh" in low or "hearing" in low) else 1
        return (lang, sdh, len(low))

    return os.path.join(d, min(cands, key=score))


def friendly_error(output: str):
    """Map vgn's raw failure output to a human sentence (or None if unknown)."""
    t = output.lower()
    if any(s in t for s in ("image/ocr-only", "pgs", "vobsub", "image-based",
                            "image subs", "couldn't pick a subtitle",
                            "no embedded subtitle streams")):
        return ("No usable text subtitles were found for this title. It likely has "
                "image-based (PGS/VobSub) subtitles or none, and no matching .srt was "
                "found next to the video. Add a text .srt beside the file (for example "
                "\"Movie.eng.srt\") and try again, or pick another item.")
    if ("winerror 2" in t or "no such file or directory" in t or "createprocess" in t):
        return ("A required program couldn't be launched. This is almost always "
                "ffmpeg/ffprobe not being found. Install ffmpeg and add it to PATH "
                "(then restart the server), or set \"ffmpeg_dir\" in the config.")
    return None


def run_job(job_id: str, video_path: str, title: str, device: str):
    job = JOBS[job_id]
    folder = job["folder"]
    os.makedirs(folder, exist_ok=True)
    out_base = os.path.join(folder, _sanitize(title))
    grabs_log = os.path.join(folder, "ffmpeg_grabs.log")
    cmd = vgn_command() + [
        "--video", video_path, "--device", device, "-o", out_base, "--title", title,
        "--hwaccel", str(CFG.get("hwaccel", "none")),
        "--workers", str(CFG.get("workers", 2)),
        "--seek-timeout", str(CFG.get("seek_timeout", 60)),
        "--sub-lang", str(CFG.get("sub_lang") or "en"),
        "--log-ffmpeg", grabs_log]
    sidecar = find_sidecar_sub(video_path)
    if sidecar:
        cmd += ["--subtitles", sidecar]
        log.info("job %s: using sidecar subtitle %r", job_id, sidecar)
    log.info("job %s: launching: %s", job_id, subprocess.list2cmdline(cmd))
    job.update(state="running", phase="Starting…", progress=0)
    vlog = None
    try:
        if not os.path.isfile(video_path):
            raise FileNotFoundError(f"video not found at {video_path!r}")
        if resolve_ffmpeg() is None:
            msg = ("ffmpeg/ffprobe isn't available on the server, so no video can be "
                   "processed. Install ffmpeg, then either add its folder to PATH and "
                   "restart this server, or set \"ffmpeg_dir\" in "
                   f"{os.path.basename(CONFIG_PATH)}.")
            log.error("job %s: %s", job_id, msg)
            job.update(state="error", phase="Failed", error=msg)
            return
        vlog = open(os.path.join(folder, "vgn.log"), "w", encoding="utf-8")
        vlog.write("CMD: " + subprocess.list2cmdline(cmd) + "\n" + "-" * 60 + "\n")
        vlog.flush()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                universal_newlines=True, encoding="utf-8",
                                errors="replace", bufsize=1, env=child_env(),
                                **new_process_group_kwargs())
        job["proc"] = proc
        if job.get("cancelled"):                 # cancelled between queue and launch
            kill_tree(proc)
            return
        tail = []
        for raw in proc.stdout:                  # universal newlines => \r yields lines
            vlog.write(raw)
            vlog.flush()
            line = raw.strip()
            if not line:
                continue
            tail.append(line)
            tail[:] = tail[-10:]
            m = _FRAMES_RE.search(line)
            if m:
                cur, tot = int(m.group(1)), int(m.group(2))
                job["progress"] = int(cur / max(tot, 1) * 100)
                job["phase"] = f"Rendering frames {cur}/{tot}"
            elif line.startswith("Extracting subs"):
                job["phase"] = "Extracting subtitles…"
            elif line.startswith("Composing"):
                job["phase"] = "Composing pages…"
            elif line.startswith("Splitting"):
                job["phase"] = "Splitting into volumes…"
            elif line.startswith("Wrote"):
                job["phase"] = "Finishing…"
        rc = proc.wait()
        if job.get("cancelled"):
            log.info("job %s: cancelled", job_id)
            return
        log.info("job %s: vgn exited rc=%s", job_id, rc)
        if rc != 0:
            out = "\n".join(tail).strip()
            log.error("job %s: vgn failed (rc=%s). Output:\n%s", job_id, rc, out)
            job.update(state="error", phase="Failed",
                       error=friendly_error(out) or f"Conversion failed (code {rc}).\n{out}")
            return
        files = sorted(f for f in os.listdir(folder) if f.lower().endswith((".pdf", ".epub")))
        if not files:
            job.update(state="error", phase="Failed",
                       error="No output file was produced.\n" + "\n".join(tail))
            return
        job.update(state="done", phase="Done", progress=100, files=files)
        log.info("job %s: done -> %s", job_id, files)
    except Exception as e:                       # noqa
        log.exception("job %s: errored", job_id)
        job.update(state="error", phase="Failed", error=str(e))
    finally:
        job["proc"] = None
        if vlog:
            try:
                vlog.close()
            except Exception:                    # noqa
                pass
        if job.get("state") == "done":
            _write_job_json(job_id, job)
            rotate_outputs(int(CFG.get("keep", 3)))
        else:                                    # error / cancelled -> drop partial
            shutil.rmtree(folder, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Flask app + auth
# --------------------------------------------------------------------------- #
app = Flask(__name__)
_PAGE_CACHE = None


def _page_html() -> str:
    global _PAGE_CACHE
    if _PAGE_CACHE is None:
        with open(os.path.join(PKG_DIR, "page.html"), encoding="utf-8") as fh:
            _PAGE_CACHE = fh.read()
    return _PAGE_CACHE


def check_auth(auth) -> bool:
    if not auth:
        return False
    u_ok = hmac.compare_digest((auth.username or "").encode(), CFG["username"].encode())
    p_ok = hmac.compare_digest((auth.password or "").encode(), CFG["password"].encode())
    return u_ok and p_ok


def require_auth(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        if not check_auth(request.authorization):
            return Response("Authentication required.", 401,
                            {"WWW-Authenticate": 'Basic realm="vgn"'})
        # State-changing requests must carry a custom header. Browsers only add one
        # after a CORS preflight, which this server never grants, so another site
        # can't make a logged-in browser start or cancel jobs (CSRF).
        if request.method == "POST" and request.headers.get("X-VGN-Request") != "1":
            return jsonify(error="Missing X-VGN-Request header."), 403
        return fn(*a, **k)
    return wrapper


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


def _json_body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _valid_key(key) -> bool:
    return bool(libmod.KEY_RE.match(str(key or "")))


def _resolve(key):
    """Item key -> (path, title, error_response)."""
    if not _valid_key(key):
        return None, None, (jsonify(error="Invalid item."), 400)
    try:
        path, title = LIB.resolve(str(key))
    except libmod.LibraryError as e:
        return None, None, (jsonify(error=str(e)), 400)
    except Exception as e:                       # noqa
        log.exception("could not resolve item %s", key)
        return None, None, (jsonify(error=f"Could not resolve item: {e}"), 400)
    if not path or not os.path.isfile(path):
        return None, None, (jsonify(error=f"File not found on server: {path}"), 400)
    return path, title, None


@app.route("/")
@require_auth
def index():
    return Response(_page_html(), mimetype="text/html")


@app.route("/api/info")
@require_auth
def api_info():
    return jsonify(version=__version__, library=LIB.kind,
                   reader=_reader is not None, reader_error=_reader_err)


@app.route("/api/search")
@require_auth
def api_search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify(results=[], error=None)
    try:
        results, err = LIB.search(q), None
    except Exception as e:                       # noqa
        results, err = [], str(e)
    log.info("search %r -> %d results%s", q, len(results), f" (error: {err})" if err else "")
    return jsonify(results=results, error=err)


@app.route("/api/convert", methods=["POST"])
@require_auth
def api_convert():
    data = _json_body()
    device = data.get("device") if data.get("device") in DEVICES else "phone"
    path, title, err = _resolve(data.get("key"))
    if err:
        return err
    log.info("convert: device=%s title=%r path=%r", device, title, path)
    job_id = uuid.uuid4().hex[:12]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = os.path.join(CFG["output_dir"], f"{stamp}_{_sanitize(title)}")
    with JOBS_LOCK:
        JOBS[job_id] = {"state": "queued", "phase": "Queued…", "progress": 0,
                        "files": [], "folder": folder, "title": title, "error": "",
                        "device": device, "created": time.time(),
                        "cancelled": False, "proc": None}
    threading.Thread(target=run_job, args=(job_id, path, title, device), daemon=True).start()
    return jsonify(job_id=job_id, title=title)


@app.route("/api/jobs")
@require_auth
def api_jobs():
    """All conversions the server knows: live (in-memory) + completed (on disk)."""
    by = {}
    for j in scan_completed():
        by[j["id"]] = {k: j[k] for k in
                       ("id", "title", "state", "phase", "progress", "files", "error", "when")}
    with JOBS_LOCK:
        for jid, j in JOBS.items():
            if j["state"] == "done" and jid not in by:
                continue                         # rotated away
            by[jid] = {"id": jid, "title": j["title"], "state": j["state"],
                       "phase": j["phase"], "progress": j["progress"],
                       "files": j["files"], "error": j.get("error", ""),
                       "when": j.get("created", 0)}
    jobs = sorted(by.values(), key=lambda x: x.get("when", 0), reverse=True)
    return jsonify(jobs=jobs)


@app.route("/api/cancel/<job_id>", methods=["POST"])
@require_auth
def api_cancel(job_id):
    job = JOBS.get(job_id)
    if not job or job["state"] not in ("queued", "running"):
        return jsonify(error="Nothing to cancel."), 400
    job["cancelled"] = True
    job.update(state="cancelled", phase="Cancelled")
    kill_tree(job.get("proc"))
    log.info("job %s: cancel requested", job_id)
    return jsonify(ok=True)


@app.route("/api/status/<job_id>")
@require_auth
def api_status(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify(error="Unknown job."), 404
    return jsonify(state=job["state"], phase=job["phase"], progress=job["progress"],
                   files=job["files"], error=job.get("error", ""), title=job["title"])


@app.route("/api/libraries")
@require_auth
def api_libraries():
    try:
        return jsonify(libraries=LIB.libraries(), error=None)
    except Exception as e:                       # noqa
        return jsonify(libraries=[], error=str(e))


@app.route("/api/browse")
@require_auth
def api_browse():
    key = request.args.get("section") or ""
    sort = "year" if (request.args.get("sort") == "year") else "title"
    try:
        offset = max(0, int(request.args.get("offset", 0)))
    except ValueError:
        offset = 0
    try:
        limit = min(200, max(10, int(request.args.get("limit", 80))))
    except ValueError:
        limit = 80
    empty = dict(items=[], jumps=[], total=0, offset=0, sort=sort)
    if not _valid_key(key):
        return jsonify(error="Invalid library.", **empty)
    try:
        base = LIB.section_items(key)
    except Exception as e:                       # noqa
        log.exception("browse section %s failed", key)
        return jsonify(error=str(e), **empty)

    if sort == "year":                           # newest first, then by title
        ordered = sorted(base, key=lambda i: (-(i.get("year") or 0), i["sort"]))
    else:
        ordered = sorted(base, key=lambda i: i["sort"])

    def group_label(i):
        if sort == "year":
            y = i.get("year") or 0
            return f"{(y // 10) * 10}s" if y else "?"
        c = i["sort"][:1].upper()
        return c if c.isalpha() else "#"

    jumps, seen = [], set()
    for idx, i in enumerate(ordered):
        lab = group_label(i)
        if lab not in seen:
            seen.add(lab)
            jumps.append({"label": lab, "offset": idx})

    window = ordered[offset:offset + limit]
    items = [{"key": i["key"],
              "label": (i["title"] + (f"  ({i['year']})" if i.get("year") else "")
                        + i.get("suffix", ""))}
             for i in window]
    return jsonify(items=items, jumps=jumps, total=len(ordered), offset=offset,
                   limit=limit, sort=sort, error=None)


@app.route("/api/seasons")
@require_auth
def api_seasons():
    key = request.args.get("show")
    if not _valid_key(key):
        return jsonify(items=[], error="Invalid show.")
    try:
        return jsonify(items=LIB.seasons(key), error=None)
    except Exception as e:                       # noqa
        return jsonify(items=[], error=str(e))


@app.route("/api/episodes")
@require_auth
def api_episodes():
    key = request.args.get("season")
    if not _valid_key(key):
        return jsonify(items=[], error="Invalid season.")
    try:
        return jsonify(items=LIB.episodes(key), error=None)
    except Exception as e:                       # noqa
        return jsonify(items=[], error=str(e))


@app.route("/download/<job_id>/<path:filename>")
@require_auth
def download(job_id, filename):
    folder = folder_for_job(job_id)
    if not folder:
        return "Unknown job.", 404
    if not filename.lower().endswith((".pdf", ".epub")):
        return "Not found.", 404
    # send_from_directory blocks path traversal; only serve from the job's folder.
    return send_from_directory(folder, filename, as_attachment=True)


# --------------------------------------------------------------------------- #
# Reader (real-time, page-by-page). See vgn/server/reader.py and docs/READER.md.
# --------------------------------------------------------------------------- #
def _read_viewport(data):
    """Pull (w, h, dpr) from a request body; returns None if implausible."""
    try:
        w = float(data.get("w") or 0)
        h = float(data.get("h") or 0)
        dpr = float(data.get("dpr") or 1) or 1.0
    except (TypeError, ValueError):
        return None
    if w < 50 or h < 50 or w > 20000 or h > 20000 or dpr <= 0 or dpr > 6:
        return None
    return w, h, dpr


@app.route("/api/read/start", methods=["POST"])
@require_auth
def api_read_start():
    if _reader is None:
        return jsonify(error=_reader_err or "Reading is unavailable on this server."), 503
    data = _json_body()
    mode = data.get("mode") if data.get("mode") in DEVICES else "phone"
    vp = _read_viewport(data)
    if not vp:
        return jsonify(error="Missing or bad viewport (w/h/dpr)."), 400
    path, title, err = _resolve(data.get("key"))
    if err:
        return err
    w, h, dpr = vp
    try:
        sess = _reader.start_session(video_path=path, title=title, mode=mode,
                                     css_w=w, css_h=h, dpr=dpr,
                                     sidecar_finder=find_sidecar_sub,
                                     movie_key=str(data.get("key")))
    except _reader.ReaderUnavailable as e:
        return jsonify(error=str(e)), 422        # e.g. only image-based subs
    except Exception as e:                       # noqa
        log.exception("read: start failed")
        return jsonify(error=str(e)), 500
    log.info("read: start mode=%s pages=%s title=%r", sess.mode, sess.pages, title)
    return jsonify(sid=sess.sid, title=title, pages=sess.pages, rows=sess.rows,
                   mode=sess.mode)


@app.route("/api/read/<sid>/page/<int:n>")
@require_auth
def api_read_page(sid, n):
    if _reader is None:
        return "Reading is unavailable on this server.", 503
    sess = _reader.get_session(sid)
    if not sess:
        return "Unknown or expired reading session.", 404
    try:
        data, ready = sess.get_page(n)
    except Exception as e:                       # noqa
        log.exception("read: page render failed")
        return str(e), 500
    resp = Response(data, mimetype="image/jpeg")
    resp.status_code = 200 if ready else 202     # 202 = not ready yet (spinner + retry)
    resp.headers["Cache-Control"] = "private, max-age=120" if ready else "no-store"
    resp.headers["X-Total-Pages"] = str(sess.pages)
    return resp


@app.route("/api/read/<sid>/viewport", methods=["POST"])
@require_auth
def api_read_viewport(sid):
    if _reader is None:
        return jsonify(error="Reading is unavailable on this server."), 503
    sess = _reader.get_session(sid)
    if not sess:
        return jsonify(error="Unknown or expired reading session."), 404
    vp = _read_viewport(_json_body())
    if not vp:
        return jsonify(error="Missing or bad viewport (w/h/dpr)."), 400
    changed = sess.set_viewport(*vp)
    return jsonify(pages=sess.pages, rows=sess.rows, changed=changed)


@app.route("/api/read/<sid>/close", methods=["POST"])
@require_auth
def api_read_close(sid):
    if _reader is not None:
        _reader.close_session(sid)
    return jsonify(ok=True)


# --------------------------------------------------------------------------- #
# SECURITY notes (read before exposing beyond your LAN):
#   * HTTP Basic Auth is only safe over HTTPS. Over plain http:// the password is
#     sent (base64, not encrypted) on every request. Fine on a trusted LAN; NOT
#     safe facing the internet. Put it behind HTTPS (Caddy/nginx, a tunnel) first.
#   * Item paths are resolved from library keys server-side; the browser never
#     supplies a path, and vgn is launched with a list argv (no shell).
#   * POSTs require a custom header, which blocks cross-site request forgery.
# --------------------------------------------------------------------------- #
def build_arg_parser():
    ap = argparse.ArgumentParser(
        prog="vgn-server",
        description="LAN web app: browse a Plex or folder library from your phone, "
                    "read videos as comics live, or convert them to PDF/EPUB.")
    ap.add_argument("--config", default=None,
                    help="Config file (default: ./vgn_server_config.json, or $VGN_CONFIG). "
                         "Created with a random password on first run.")
    ap.add_argument("--media", action="append", default=None, metavar="FOLDER",
                    help="Serve this folder of videos instead of Plex (repeatable). "
                         "Overrides media_folders in the config for this run.")
    ap.add_argument("--host", default=None, help="Interface to bind (default 0.0.0.0)")
    ap.add_argument("--port", type=int, default=None, help="Port (default 8080)")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return ap


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    overrides = {"host": args.host, "port": args.port}
    if args.media:
        overrides.update(library="folders", media_folders=args.media)
    configure(args.config, overrides)
    if CFG.get("_created"):
        print(f"Created {CONFIG_PATH}")
    print("=" * 60)
    print(f"  vgn server {__version__}")
    print(f"  Library    : {LIB.describe()}")
    print(f"  Login      : {CFG['username']} / {CFG['password']}")
    print(f"  Output dir : {CFG['output_dir']}  (keep newest {CFG['keep']})")
    print(f"  Config     : {CONFIG_PATH}")
    print(f"  Reader     : {'ready' if _reader else _reader_err}")
    print(f"  Open on your phone:  http://<this-machine-ip>:{CFG['port']}")
    print("=" * 60)
    host, port = CFG["host"], int(CFG["port"])
    try:
        from waitress import serve               # production-grade WSGI if installed
        log.info("starting waitress on %s:%s", host, port)
        serve(app, host=host, port=port, threads=16)
    except ImportError:
        log.info("starting Flask's built-in server on %s:%s", host, port)
        app.run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    main()
