"""Run the real CLI on a synthetic clip (needs ffmpeg)."""
import os
import zipfile

import pytest
from pypdf import PdfReader

from vgn import core

from .conftest import needs_ffmpeg

pytestmark = needs_ffmpeg


def test_phone_pdf_and_epub_with_text_layer(clip, tmp_path):
    video, srt = clip
    out = tmp_path / "book"
    core.main(["--video", video, "--subtitles", srt, "--device", "phone",
               "--format", "both", "-o", str(out), "--title", "Test Book", "--quiet"])
    reader = PdfReader(f"{out}.pdf")
    assert reader.metadata.title == "Test Book"
    text = " ".join(p.extract_text() for p in reader.pages)
    assert "Hello there. This is a test." in text
    assert "[door creaks]" in text
    assert len(reader.pages) >= 2
    with zipfile.ZipFile(f"{out}.epub") as zf:
        assert any("door creaks" in zf.read(n).decode()
                   for n in zf.namelist() if n.endswith(".xhtml"))
    assert not os.path.exists(f"{out}_frames")       # intermediates cleaned up


def test_embedded_subtitles_are_found(clip_with_embedded_subs, tmp_path, capsys):
    core.main(["--video", clip_with_embedded_subs, "--list-subs"])
    assert "English SDH" in capsys.readouterr().out
    out = tmp_path / "kindle"
    core.main(["--video", clip_with_embedded_subs, "--device", "kindle",
               "-o", str(out), "--quiet"])
    assert os.path.getsize(f"{out}.epub") > 1000


def test_no_subs_and_frames_only(clip, tmp_path):
    video, _srt = clip
    out = tmp_path / "silent"
    core.main(["--video", video, "--no-subs", "--interval", "10", "-o", str(out),
               "--frames-only", "--quiet"])
    frames = sorted(f for f in os.listdir(f"{out}_frames") if f.endswith(".jpg"))
    assert len(frames) == 2                           # t=10 and t=20
    assert not os.path.exists(f"{out}.pdf")


def test_styles_and_grid(clip, tmp_path):
    video, srt = clip
    out = tmp_path / "grid"
    core.main(["--video", video, "--subtitles", srt, "--style", "halftone",
               "--cols", "2", "--rows", "2", "--width", "320", "--end", "12",
               "--max-filesize", "0.05", "-o", str(out), "--quiet", "--no-batch"])
    vols = sorted(p for p in os.listdir(tmp_path) if p.startswith("grid") and
                  p.endswith(".pdf"))
    assert vols, "expected at least one PDF"


def test_missing_subtitles_is_a_clear_error(clip, tmp_path):
    video, _srt = clip
    with pytest.raises(SystemExit, match="No embedded subtitle streams"):
        core.main(["--video", video, "-o", str(tmp_path / "x"), "--quiet"])
