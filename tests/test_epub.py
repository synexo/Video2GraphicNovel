import zipfile

from PIL import Image

from vgn.epub import write_image_epub


def test_epub_structure(tmp_path):
    imgs = []
    for i in range(3):
        p = tmp_path / f"{i}.jpg"
        Image.new("RGB", (100, 140), (i * 40, 0, 0)).save(p, "JPEG")
        imgs.append((str(p), f'Caption <{i}> & "quoted"'))
    out = tmp_path / "book.epub"
    write_image_epub(str(out), imgs, title="A & B", language="fr",
                     fixed_layout=True, viewport=(100, 140), toc_every=2)
    with zipfile.ZipFile(out) as zf:
        first = zf.infolist()[0]
        assert first.filename == "mimetype" and first.compress_type == zipfile.ZIP_STORED
        assert zf.read("mimetype") == b"application/epub+zip"
        opf = zf.read("OEBPS/content.opf").decode()
        assert "pre-paginated" in opf and "A &amp; B" in opf and ">fr<" in opf
        assert opf.count("<itemref") == 3
        page = zf.read("OEBPS/page_00001.xhtml").decode()
        assert 'alt="Caption &lt;0&gt; &amp; &quot;quoted&quot;"' in page
        assert 'width=100, height=140' in page
        nav = zf.read("OEBPS/nav.xhtml").decode()
        assert nav.count("<li>") == 2                # pages 1 and 3
        assert zf.testzip() is None
