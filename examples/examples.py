#!/usr/bin/env python3
"""
Download the example films and turn them into graphic novels.

    python examples/examples.py list
    python examples/examples.py fetch  [NAME ...]     # into examples/media/
    python examples/examples.py build  [NAME ...]     # full books into examples/output/
    python examples/examples.py samples [NAME ...]    # short excerpts + previews into examples/samples/

NAME is a key from examples/catalog.json (default: all). Every film here is public
domain or under an open license; see examples/README.md for the details and credits.
Downloads are checked against the MD5 sums in the catalog.

SPDX-License-Identifier: MIT
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
MEDIA = os.path.join(HERE, "media")
OUTPUT = os.path.join(HERE, "output")
SAMPLES = os.path.join(HERE, "samples")

# Each full build: (suffix, extra vgn arguments)
BUILDS = [
    ("phone", ["--device", "phone", "--format", "both"]),
    ("kindle", ["--device", "kindle"]),
    ("comic", ["--style", "halftone", "--cols", "2", "--rows", "3", "--width", "640",
               "--caption-bg", "outline"]),
]


def load_catalog():
    with open(os.path.join(HERE, "catalog.json"), encoding="utf-8") as fh:
        return json.load(fh)


def md5sum(path, chunk=1 << 20):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def download(url, dest):
    tmp = dest + ".part"
    print(f"  downloading {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "video2graphicnovel-examples"})
    with urllib.request.urlopen(req) as resp, open(tmp, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            block = resp.read(1 << 20)
            if not block:
                break
            out.write(block)
            done += len(block)
            if total:
                print(f"\r  {done / 1e6:7.1f} / {total / 1e6:.1f} MB", end="", flush=True)
    print()
    os.replace(tmp, dest)


def fetch(name, entry):
    os.makedirs(MEDIA, exist_ok=True)
    v = entry["video"]
    target = os.path.join(MEDIA, v["file"])
    if os.path.exists(target) and md5sum(target) == v["md5"]:
        print(f"{name}: video already present")
    else:
        if v.get("zip_member"):
            zpath = target + ".zip"
            download(v["url"], zpath)
            with zipfile.ZipFile(zpath) as zf:
                with zf.open(v["zip_member"]) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
            os.remove(zpath)
        else:
            download(v["url"], target)
        got = md5sum(target)
        if got != v["md5"]:
            sys.exit(f"{name}: checksum mismatch for {target} (got {got}, want {v['md5']})")
        print(f"{name}: video OK")
    s = entry.get("subtitles", {})
    if s.get("url"):
        sub = os.path.join(MEDIA, s["file"])
        if not (os.path.exists(sub) and md5sum(sub) == s["md5"]):
            download(s["url"], sub)
            if md5sum(sub) != s["md5"]:
                sys.exit(f"{name}: checksum mismatch for {sub}")
        print(f"{name}: subtitles OK")


def vgn_inputs(name, entry):
    """Base vgn arguments (video + subtitle source) for an example."""
    video = os.path.join(MEDIA, entry["video"]["file"])
    if not os.path.exists(video):
        sys.exit(f"{name}: {video} is missing; run `examples.py fetch {name}` first")
    args = ["--video", video]
    s = entry.get("subtitles", {})
    if s.get("embedded"):
        args += ["--sub-lang", s["embedded"]]
    elif s.get("url"):
        args += ["--subtitles", os.path.join(MEDIA, s["file"])]
    elif s.get("file"):
        args += ["--subtitles", os.path.join(HERE, s["file"])]
    return args


def run_vgn(args):
    cmd = [sys.executable, "-m", "vgn"] + args
    print("  $ vgn " + " ".join(a if " " not in a else f'"{a}"' for a in args[0:]))
    subprocess.run(cmd, check=True)


def build(name, entry):
    os.makedirs(OUTPUT, exist_ok=True)
    title = f"{entry['title']} ({entry['year']})"
    for suffix, extra in BUILDS:
        out = os.path.join(OUTPUT, f"{name}_{suffix}")
        run_vgn(vgn_inputs(name, entry) + extra + ["-o", out, "--title", title, "--quiet"])
        for ext in (".pdf", ".epub"):
            if os.path.exists(out + ext):
                print(f"  wrote {out + ext} ({os.path.getsize(out + ext) / 1e6:.1f} MB)")


def samples(name, entry):
    """Short excerpts (small enough to keep in the repository) plus preview pages."""
    os.makedirs(SAMPLES, exist_ok=True)
    s = entry["sample"]
    title = f"{entry['title']} ({entry['year']}), excerpt"
    window = ["--start", str(s["start"]), "--end", str(s["end"])]
    base = vgn_inputs(name, entry)
    out = os.path.join(SAMPLES, f"{name}_phone")
    run_vgn(base + window + ["--device", "phone", "--quality", "45", "-o", out,
                             "--title", title, "--quiet"])
    out = os.path.join(SAMPLES, f"{name}_kindle")
    run_vgn(base + window + ["--device", "kindle", "-o", out, "--title", title, "--quiet"])
    # A preview image of one phone page with dialogue, for the README.
    out = os.path.join(SAMPLES, f"{name}_preview")
    work = out + "_tmp"
    run_vgn(base + window + ["--device", "phone", "--format", "pdf", "--quality", "70",
                             "-o", work, "--quiet", "--keep-frames"])
    _preview_from_frames(work + "_frames", out + ".jpg")
    shutil.rmtree(work + "_frames", ignore_errors=True)
    os.remove(work + ".pdf")


def _preview_from_frames(frames_dir, dest, count=4, width=540):
    """Stack a run of captioned frames (the first stretch with the most dialogue)
    into one portrait preview image."""
    from PIL import Image, ImageStat
    files = sorted(f for f in os.listdir(frames_dir) if f.endswith(".jpg"))
    if not files:
        return

    def caption_contrast(f):
        with Image.open(os.path.join(frames_dir, f)) as im:
            w, h = im.size
            return ImageStat.Stat(im.convert("L").crop((0, int(h * .7), w, h))).stddev[0]

    best = max(range(max(1, len(files) - count + 1)),
               key=lambda i: sum(caption_contrast(f) for f in files[i:i + count]))
    tiles = []
    for f in files[best:best + count]:
        im = Image.open(os.path.join(frames_dir, f)).convert("RGB")
        tiles.append(im.resize((width, round(im.height * width / im.width)), Image.LANCZOS))
    g = 10
    page = Image.new("RGB", (width + 2 * g, sum(t.height for t in tiles) + g * (len(tiles) + 1)),
                     (255, 255, 255))
    y = g
    for t in tiles:
        page.paste(t, (g, y))
        y += t.height + g
    page.save(dest, "JPEG", quality=80, optimize=True)
    print(f"  wrote {dest}")


def main():
    cat = load_catalog()
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=["list", "fetch", "build", "samples"])
    ap.add_argument("names", nargs="*", help=f"examples (default all): {', '.join(cat)}")
    a = ap.parse_args()
    names = a.names or list(cat)
    for n in names:
        if n not in cat:
            sys.exit(f"unknown example {n!r}; choose from {', '.join(cat)}")
    for n in names:
        e = cat[n]
        if a.command == "list":
            print(f"{n:28} {e['title']} ({e['year']}) - {e['license']}")
        else:
            print(f"== {n}: {e['title']} ({e['year']})")
            {"fetch": fetch, "build": build, "samples": samples}[a.command](n, e)


if __name__ == "__main__":
    main()
