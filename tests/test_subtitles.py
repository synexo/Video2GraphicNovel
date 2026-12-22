from vgn.core import clean_cue_text, parse_srt, select_subtitle_stream


def test_clean_keeps_sdh_and_strips_tags():
    assert clean_cue_text("<i>Hello</i>\n{\\an8}world") == "Hello world"
    assert clean_cue_text("[door creaks]") == "[door creaks]"
    assert clean_cue_text("(whispering)  <font color=red>hi</font>") == "(whispering) hi"


def test_parse_srt(tmp_path):
    p = tmp_path / "a.srt"
    p.write_bytes("\ufeff2\r\n00:00:05.5 --> 00:00:06,000\r\nSecond\r\n\r\n"
                  "1\r\n00:00:01,000 --> 00:00:02,000\r\n<b>First</b>\r\nline two\r\n\r\n"
                  "3\r\n00:00:09,000 --> 00:00:08,000\r\nbackwards, dropped\r\n"
                  .encode("utf-8"))
    cues = parse_srt(str(p))
    assert [c.text for c in cues] == ["First line two", "Second"]
    assert cues[0].start == 1.0 and cues[0].end == 2.0
    assert cues[1].start == 5.5


def test_parse_srt_double_converted_line_endings(tmp_path):
    p = tmp_path / "b.srt"
    p.write_bytes(b"1\r\r\n00:00:01,000 --> 00:00:02,000\r\r\nHello\r\r\nthere\r\r\n\r\r\n"
                  b"2\r\r\n00:00:03,000 --> 00:00:04,000\r\r\nAgain\r\r\n")
    assert [c.text for c in parse_srt(str(p))] == ["Hello there", "Again"]


def _stream(index, lang, sdh=False, forced=False, codec="subrip"):
    return {"index": index, "codec": codec, "lang": lang, "title": "",
            "forced": forced, "sdh": sdh}


def test_select_prefers_language_then_sdh_and_avoids_forced():
    streams = [_stream(2, "eng", forced=True), _stream(3, "eng"),
               _stream(4, "eng", sdh=True), _stream(5, "spa", sdh=True),
               _stream(6, "eng", codec="hdmv_pgs_subtitle")]
    assert select_subtitle_stream(streams, ["en"], None)["index"] == 4
    assert select_subtitle_stream(streams, ["es"], None)["index"] == 5
    assert select_subtitle_stream(streams, ["fr"], None) is None    # ambiguous
    assert select_subtitle_stream([_stream(7, "fre")], ["en"], None)["index"] == 7
