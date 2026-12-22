import shutil
import subprocess

import pytest

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg/ffprobe not on PATH")

SRT = """1
00:00:01,000 --> 00:00:03,500
Hello there. <i>This</i> is a test.

2
00:00:05,000 --> 00:00:08,000
[door creaks]

3
00:00:20,000 --> 00:00:24,000
A much longer caption that keeps going so that we can see wrapping behave across
several lines of the panel.
"""


@pytest.fixture(scope="session")
def clip(tmp_path_factory):
    """A 30-second synthetic 16:9 video plus a matching .srt."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg/ffprobe not on PATH")
    d = tmp_path_factory.mktemp("clip")
    video = d / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc2=size=640x360:rate=24", "-t", "30",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True)
    srt = d / "clip.srt"
    srt.write_text(SRT, encoding="utf-8")
    return str(video), str(srt)


@pytest.fixture(scope="session")
def clip_with_embedded_subs(clip, tmp_path_factory):
    """The same clip as .mkv with the .srt muxed in as an English SDH track."""
    video, srt = clip
    d = tmp_path_factory.mktemp("mkv")
    out = d / "embedded.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", video, "-i", srt,
                    "-map", "0:v", "-map", "1:s", "-c", "copy", "-c:s", "srt",
                    "-metadata:s:s:0", "language=eng",
                    "-metadata:s:s:0", "title=English SDH", str(out)], check=True)
    return str(out)
