import os

import pytest

from vgn.core import (Cue, OutputPage, _load_font, build_plan, center_crop_dims,
                      fit_panels_portrait, parse_aspect, split_into_volumes, wrap_lines)


@pytest.fixture(scope="module")
def font():
    return _load_font(None, 36)


def test_gap_fillers_keep_panels_close(font):
    cues = [Cue(1.0, 3.0, "one"), Cue(40.0, 42.0, "two")]
    plan = build_plan(cues, 60.0, 1.5, 5.0, font, 1280, 720)
    times = [p.time for p in plan]
    assert times == sorted(times)
    assert [p.index for p in plan] == list(range(len(plan)))
    gaps = [b - a for a, b in zip([0.0] + times, times + [60.0])]
    assert max(gaps) <= 5.0 + 2.0          # interval + filler margin
    assert sum(1 for p in plan if p.text) == 2


def test_offset_clamped_inside_short_cue(font):
    plan = build_plan([Cue(10.0, 10.5, "short")], 30.0, 1.5, 100.0, font, 1280, 720)
    (p,) = [p for p in plan if p.text]
    assert 10.0 <= p.time < 10.5


def test_long_caption_is_split_not_dropped(font):
    text = " ".join(["word"] * 400)
    plan = build_plan([Cue(0.0, 20.0, text)], 30.0, 1.5, 100.0, font, 320, 180)
    captioned = [p for p in plan if p.text]
    assert len(captioned) > 1
    assert " ".join(p.text.replace("\n", " ") for p in captioned).split() == text.split()
    assert len({p.time for p in captioned}) == len(captioned)


def test_wrap_never_exceeds_width(font):
    lines = wrap_lines("averyveryveryverylongunbrokentokenthatcannotfit and more", font, 200)
    assert all(font.getlength(l) <= 200 for l in lines)


def test_no_cues_gives_interval_only_book(font):
    plan = build_plan([], 30.0, 1.5, 5.0, font, 640, 360)
    assert plan and all(p.text is None for p in plan)


def test_fit_panels_portrait_phone():
    rows, fw, gx, gy = fit_panels_portrait(16 / 9, 1080, 2400, 16)
    assert rows == 3
    assert fw <= 1080 and fw % 2 == 0
    assert rows * (fw * 9 / 16) + (rows + 1) * gy <= 2400 + rows


def test_crop_and_aspect():
    assert parse_aspect("16:9") == pytest.approx(16 / 9)
    assert parse_aspect("2.39") == pytest.approx(2.39)
    with pytest.raises(SystemExit):
        parse_aspect("wide")
    cw, ch = center_crop_dims(1920, 1080, 2.39)
    assert cw == 1920 and ch % 2 == 0 and cw / ch == pytest.approx(2.39, rel=0.01)


def test_split_into_volumes(tmp_path):
    pages = []
    for i in range(10):
        p = tmp_path / f"{i}.jpg"
        p.write_bytes(b"x" * 1000)
        pages.append(OutputPage(str(p), []))
    vols = split_into_volumes(pages, 3500)
    assert sum(len(v) for v in vols) == 10
    assert all(sum(os.path.getsize(p.image_path) for p in v) <= 3500 for v in vols)
    assert split_into_volumes(pages, None) == [pages]


def test_gui_parser_builds_without_a_display(monkeypatch):
    """build_parser(gui=True) must accept Gooey's extra keyword arguments."""
    import argparse
    import sys
    import types

    class GooeyParser(argparse.ArgumentParser):
        def add_argument_group(self, *a, **k):
            g = super().add_argument_group(*a, **k)
            orig = g.add_argument

            def add_argument(*aa, **kk):
                kk.pop("widget", None)
                kk.pop("gooey_options", None)
                return orig(*aa, **kk)
            g.add_argument = add_argument
            return g

    monkeypatch.setitem(sys.modules, "gooey", types.SimpleNamespace(GooeyParser=GooeyParser))
    from vgn.core import build_parser
    ns = build_parser(gui=True).parse_args(["--video", "x.mkv", "--device", "phone"])
    assert ns.video == "x.mkv" and ns.device == "phone"
