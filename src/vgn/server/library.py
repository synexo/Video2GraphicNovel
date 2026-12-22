"""
vgn.server.library — where the web app finds videos.

Two backends share one small interface, so the web page doesn't care which is in use:

* PlexLibrary   — browse/search a Plex Media Server and resolve items to their files.
* FolderLibrary — no Plex needed: scan one or more folders on disk for video files.

The browser only ever sends an item *key*; the server maps keys to file paths, so a
client can never name an arbitrary path on the server.

SPDX-License-Identifier: MIT
"""
import hashlib
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple

VIDEO_EXTS = (".mkv", ".mp4", ".m4v", ".mov", ".avi", ".webm", ".ogv", ".mpg",
              ".mpeg", ".ts", ".m2ts", ".wmv", ".flv")

# Keys are short opaque ids (Plex ratingKeys are digits; folder keys are hex).
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class LibraryError(RuntimeError):
    pass


class Library:
    """Interface. Every method may raise LibraryError with a user-facing message."""
    kind = "base"

    def libraries(self) -> List[dict]:              # [{key, title, type}]
        raise NotImplementedError

    def section_items(self, key: str) -> List[dict]:  # [{key, title, sort, year}]
        raise NotImplementedError

    def search(self, query: str, limit: int = 40) -> List[dict]:  # [{key,label,type}]
        raise NotImplementedError

    def resolve(self, key: str) -> Tuple[str, str]:   # (file path, display label)
        raise NotImplementedError

    def seasons(self, show_key: str) -> List[dict]:   # [{key, label}]
        raise LibraryError("This library has no TV shows.")

    def episodes(self, season_key: str) -> List[dict]:  # [{key, label}]
        raise LibraryError("This library has no TV shows.")

    def describe(self) -> str:
        return self.kind


# --------------------------------------------------------------------------- #
# Plex
# --------------------------------------------------------------------------- #
def find_plex_token() -> str:
    """Auto-discover the Plex token on the same machine.
    Windows: HKCU\\Software\\Plex, Inc.\\Plex Media Server (the token is in the
    registry, NOT Preferences.xml). Linux/macOS: Preferences.xml. Requires running as
    the same user that runs/claimed Plex."""
    if os.name == "nt":
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Plex, Inc.\Plex Media Server")
            try:
                val, _ = winreg.QueryValueEx(key, "PlexOnlineToken")
                if val:
                    return str(val)
            finally:
                winreg.CloseKey(key)
        except OSError:
            pass

    candidates = [
        "/var/lib/plexmediaserver/Library/Application Support/"
        "Plex Media Server/Preferences.xml",
        os.path.expanduser("~/Library/Application Support/Plex Media Server/"
                           "Preferences.xml"),
        os.path.expanduser("~/.config/Plex Media Server/Preferences.xml"),
    ]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(local, "Plex Media Server", "Preferences.xml"))
    for p in candidates:
        if os.path.isfile(p):
            try:
                tok = ET.parse(p).getroot().get("PlexOnlineToken")
                if tok:
                    return tok
            except Exception:                    # noqa
                pass
    return ""


def _plex_label(it) -> str:
    t = getattr(it, "type", "")
    title = getattr(it, "title", "?")
    if t == "episode":
        show = getattr(it, "grandparentTitle", "")
        s = getattr(it, "parentIndex", None)
        e = getattr(it, "index", None)
        code = f"S{s:02d}E{e:02d}" if (s is not None and e is not None) else ""
        return " — ".join(x for x in (show, code, title) if x)
    yr = getattr(it, "year", None)
    return f"{title} ({yr})" if yr else title


def _plex_path(it) -> Optional[str]:
    try:
        return it.media[0].parts[0].file
    except Exception:                            # noqa
        return None


class PlexLibrary(Library):
    kind = "plex"
    SECTION_TTL = 300

    def __init__(self, url: str, token: str, log=None):
        self.url = url
        self.token = token
        self.log = log
        self._server = None
        self._err = None
        self._lock = threading.Lock()
        self._section_cache: Dict[str, Tuple[float, List[dict]]] = {}

    def describe(self) -> str:
        return f"Plex at {self.url}"

    def server(self):
        with self._lock:
            if self._server is not None:
                return self._server
            if self._err is not None:
                raise LibraryError(self._err)
            try:
                from plexapi.server import PlexServer
            except ImportError:
                self._err = ("plexapi isn't installed. Install it with "
                             "pip install \"video2graphicnovel[plex]\", or use a folder "
                             "library instead (see docs/SERVER.md).")
                raise LibraryError(self._err)
            if not self.token:
                self._err = ("No Plex token (set plex_token in the config, or run this "
                             "as the same user as Plex so its token can be read).")
                raise LibraryError(self._err)
            try:
                self._server = PlexServer(self.url, self.token)
                if self.log:
                    self.log.info("connected to Plex at %s (%s)", self.url,
                                  getattr(self._server, "friendlyName", "?"))
            except Exception as e:               # noqa
                self._err = f"Plex connection failed: {e}"
                raise LibraryError(self._err)
            return self._server

    def libraries(self):
        out = []
        for s in self.server().library.sections():
            if s.type in ("movie", "show"):
                out.append({"key": str(s.key), "title": s.title, "type": s.type})
        return out

    def section_items(self, key):
        now = time.time()
        hit = self._section_cache.get(key)
        if hit and now - hit[0] < self.SECTION_TTL:
            return hit[1]
        sec = self.server().library.sectionByID(int(key))
        items = []
        for it in sec.all():
            sort = (getattr(it, "titleSort", None) or getattr(it, "title", "")
                    or "").lower()
            items.append({"key": str(it.ratingKey), "title": getattr(it, "title", "?"),
                          "sort": sort, "year": getattr(it, "year", None)})
        items.sort(key=lambda x: x["sort"])
        self._section_cache[key] = (now, items)
        return items

    def search(self, query, limit=40):
        out = []
        for it in self.server().search(query, limit=limit):
            if getattr(it, "type", "") not in ("movie", "episode"):
                continue
            if not _plex_path(it):
                continue
            out.append({"key": str(it.ratingKey), "label": _plex_label(it),
                        "type": it.type})
        return out

    def resolve(self, key):
        if not str(key).isdigit():
            raise LibraryError("Invalid item.")
        it = self.server().fetchItem(int(key))
        path = _plex_path(it)
        if not path:
            raise LibraryError("That item has no media file.")
        return path, _plex_label(it)

    def seasons(self, show_key):
        show = self.server().fetchItem(int(show_key))
        return [{"key": str(s.ratingKey),
                 "label": (s.title or f"Season {getattr(s, 'index', '?')}")}
                for s in show.seasons()]

    def episodes(self, season_key):
        season = self.server().fetchItem(int(season_key))
        items = []
        for e in season.episodes():
            idx = getattr(e, "index", None)
            code = f"E{idx:02d}" if idx is not None else ""
            items.append({"key": str(e.ratingKey),
                          "label": " · ".join(x for x in (code, e.title) if x)})
        return items


# --------------------------------------------------------------------------- #
# Plain folders
# --------------------------------------------------------------------------- #
_YEAR_RE = re.compile(r"[\(\[\s._-]((?:19|20)\d\d)[\)\]\s._-]")


def title_from_filename(name: str) -> Tuple[str, Optional[int]]:
    """'Night.of.the.Living.Dead.1968.mp4' -> ('Night of the Living Dead', 1968)."""
    stem = os.path.splitext(os.path.basename(name))[0]
    year = None
    m = _YEAR_RE.search(f" {stem} ")
    if m:
        year = int(m.group(1))
        stem = f" {stem} "[:m.start() + 1].strip() or stem
    title = re.sub(r"[._]+", " ", stem)
    title = re.sub(r"\s+", " ", title).strip(" -([") or os.path.basename(name)
    return title, year


class FolderLibrary(Library):
    """Each configured folder is one 'movie' section; every video file under it
    (recursively) is an item. Keys are stable hashes of the file path."""
    kind = "folders"
    SCAN_TTL = 120

    def __init__(self, folders, log=None):
        self.sections = []                       # [(key, title, abs_path)]
        for i, f in enumerate(folders or []):
            if isinstance(f, dict):
                path, title = f.get("path", ""), f.get("title")
            else:
                path, title = str(f), None
            path = os.path.abspath(os.path.expanduser(path))
            title = title or os.path.basename(path.rstrip("\\/")) or path
            self.sections.append((f"f{i}", title, path))
        self.log = log
        self._lock = threading.Lock()
        self._scan: Dict[str, Tuple[float, List[dict]]] = {}
        self._paths: Dict[str, str] = {}         # item key -> absolute file path

    def describe(self) -> str:
        return "folders: " + ", ".join(p for _k, _t, p in self.sections)

    @staticmethod
    def _key_for(path: str) -> str:
        return hashlib.sha1(os.path.normcase(path).encode("utf-8", "replace")
                            ).hexdigest()[:16]

    def _items(self, skey: str) -> List[dict]:
        sec = next((s for s in self.sections if s[0] == skey), None)
        if not sec:
            raise LibraryError("Unknown library.")
        now = time.time()
        with self._lock:
            hit = self._scan.get(skey)
            if hit and now - hit[0] < self.SCAN_TTL:
                return hit[1]
        _k, _t, root = sec
        if not os.path.isdir(root):
            raise LibraryError(f"Folder not found on the server: {root}")
        items = []
        for dirpath, dirnames, files in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in files:
                if fn.startswith(".") or not fn.lower().endswith(VIDEO_EXTS):
                    continue
                full = os.path.join(dirpath, fn)
                title, year = title_from_filename(fn)
                rel_dir = os.path.relpath(dirpath, root)
                where = "" if rel_dir in (".", "") else rel_dir.replace(os.sep, " / ")
                key = self._key_for(full)
                items.append({"key": key, "title": title, "year": year,
                              "suffix": f"  [{where}]" if where else "",
                              "sort": f"{title} {where}".lower(), "path": full})
        items.sort(key=lambda x: x["sort"])
        with self._lock:
            self._scan[skey] = (now, items)
            for it in items:
                self._paths[it["key"]] = it["path"]
        return items

    def libraries(self):
        if not self.sections:
            raise LibraryError("No media folders are configured "
                               "(set media_folders in the config, or use --media).")
        return [{"key": k, "title": t, "type": "movie"} for k, t, _p in self.sections]

    def section_items(self, key):
        return [{k: v for k, v in it.items() if k != "path"} for it in self._items(key)]

    def _all(self):
        out = []
        for k, _t, _p in self.sections:
            try:
                out += self._items(k)
            except LibraryError:
                continue
        return out

    def search(self, query, limit=40):
        words = [w for w in re.split(r"\s+", query.lower()) if w]
        out = []
        for it in self._all():
            hay = f"{it['title']} {it.get('year') or ''} {os.path.basename(it['path'])}".lower()
            if all(w in hay for w in words):
                label = (it["title"] + (f" ({it['year']})" if it.get("year") else "")
                         + it.get("suffix", ""))
                out.append({"key": it["key"], "label": label, "type": "movie"})
                if len(out) >= limit:
                    break
        return out

    def resolve(self, key):
        with self._lock:
            path = self._paths.get(key)
        if not path:
            self._all()                          # (re)scan, then try again
            with self._lock:
                path = self._paths.get(key)
        if not path:
            raise LibraryError("Unknown item (the library may have changed; search again).")
        title, year = title_from_filename(path)
        return path, (f"{title} ({year})" if year else title)


def make_library(cfg: dict, log=None) -> Library:
    """Pick the backend from the config: library = "plex" | "folders" | "auto".
    auto -> folders if media_folders is set, else Plex."""
    kind = str(cfg.get("library") or "auto").lower()
    folders = cfg.get("media_folders") or []
    if kind == "auto":
        kind = "folders" if folders else "plex"
    if kind == "folders":
        return FolderLibrary(folders, log=log)
    token = cfg.get("plex_token") or find_plex_token()
    return PlexLibrary(cfg.get("plex_url") or "http://localhost:32400", token, log=log)
