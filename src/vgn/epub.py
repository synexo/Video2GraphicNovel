"""
vgn.epub — a small, dependency-free EPUB 3 writer for image books.

vgn only ever needs one shape of e-book: a sequence of full-page JPEG images, each
with its caption text as the image's alternative text. That is easy to write by
hand (an EPUB is a zip of XHTML, an OPF package file and the images), so this
module does it with the standard library instead of pulling in a general EPUB
library.

The output is EPUB 3 with an EPUB 2 NCX table of contents as well, so older readers
can navigate it. Fixed-layout ("pre-paginated") books also carry the Kindle KF8
`original-resolution` hint, which Send-to-Kindle uses to keep one image per screen.

SPDX-License-Identifier: MIT
"""

import datetime as _dt
import hashlib
import os
import zipfile
from typing import Iterable, List, Optional, Sequence, Tuple


def xml_escape(s: str) -> str:
    """Escape text for use in XML character data or a double-quoted attribute."""
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


_CONTAINER = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
    '  <rootfiles>\n'
    '    <rootfile full-path="OEBPS/content.opf" '
    'media-type="application/oebps-package+xml"/>\n'
    '  </rootfiles>\n'
    '</container>\n')


def _page_xhtml(img_href: str, alt: str, lang: str, title: str,
                viewport: Optional[Tuple[int, int]]) -> str:
    head_meta = ""
    if viewport:
        vw, vh = viewport
        head_meta = f'<meta name="viewport" content="width={vw}, height={vh}"/>\n'
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" '
        f'xml:lang="{xml_escape(lang)}" lang="{xml_escape(lang)}">\n'
        '<head>\n'
        '<meta charset="UTF-8"/>\n'
        f'<title>{xml_escape(title)}</title>\n'
        f'{head_meta}'
        '<link href="style.css" rel="stylesheet" type="text/css"/>\n'
        '</head>\n'
        f'<body><div class="page"><img src="{img_href}" alt="{xml_escape(alt)}"/></div></body>\n'
        '</html>\n')


def _nav_xhtml(title: str, lang: str, links: Sequence[Tuple[str, str]]) -> str:
    items = "\n".join(f'      <li><a href="{href}">{xml_escape(label)}</a></li>'
                      for href, label in links)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" '
        f'xml:lang="{xml_escape(lang)}" lang="{xml_escape(lang)}">\n'
        f'<head><meta charset="UTF-8"/><title>{xml_escape(title)}</title></head>\n'
        '<body>\n'
        '  <nav epub:type="toc" id="toc">\n'
        f'    <h1>{xml_escape(title)}</h1>\n'
        '    <ol>\n'
        f'{items}\n'
        '    </ol>\n'
        '  </nav>\n'
        '</body>\n'
        '</html>\n')


def _ncx(uid: str, title: str, links: Sequence[Tuple[str, str]]) -> str:
    points = "\n".join(
        f'    <navPoint id="np{i + 1}" playOrder="{i + 1}">'
        f'<navLabel><text>{xml_escape(label)}</text></navLabel>'
        f'<content src="{href}"/></navPoint>'
        for i, (href, label) in enumerate(links))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        '  <head>\n'
        f'    <meta name="dtb:uid" content="{xml_escape(uid)}"/>\n'
        '    <meta name="dtb:depth" content="1"/>\n'
        '    <meta name="dtb:totalPageCount" content="0"/>\n'
        '    <meta name="dtb:maxPageNumber" content="0"/>\n'
        '  </head>\n'
        f'  <docTitle><text>{xml_escape(title)}</text></docTitle>\n'
        '  <navMap>\n'
        f'{points}\n'
        '  </navMap>\n'
        '</ncx>\n')


def write_image_epub(out_path: str,
                     pages: Iterable[Tuple[str, str]],
                     title: str,
                     language: str = "en",
                     fixed_layout: bool = True,
                     viewport: Optional[Tuple[int, int]] = None,
                     identifier: Optional[str] = None,
                     creator: str = "",
                     toc_every: int = 25,
                     modified: Optional[_dt.datetime] = None) -> None:
    """
    Write an EPUB whose pages are images.

    pages        iterable of (jpeg_path, alt_text); alt_text may be "".
    fixed_layout pre-paginated: one image per screen, viewport = page pixel size.
    viewport     (width, height) of a page in pixels (fixed layout only).
    toc_every    add a table-of-contents entry every N pages.
    """
    pages = list(pages)
    if not pages:
        raise ValueError("write_image_epub: no pages")
    language = (language or "en").strip() or "en"
    if identifier is None:
        h = hashlib.sha1(title.encode("utf-8", "replace"))
        for p, _alt in pages[:3]:
            h.update(os.path.basename(p).encode())
        identifier = f"urn:vgn:{h.hexdigest()[:16]}"
    stamp = (modified or _dt.datetime.now(_dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if fixed_layout and not viewport:
        viewport = (1264, 1680)

    if fixed_layout:
        css = ("@page{margin:0}html,body{margin:0;padding:0;width:100%;height:100%;"
               "background:#fff}div.page{width:100%;height:100%}"
               "img{display:block;width:100%;height:100%}")
    else:
        css = ("body{margin:0;padding:0;background:#fff}"
               "img{display:block;margin:0 auto;max-width:100%;max-height:100vh}")

    manifest: List[str] = []
    spine: List[str] = []
    links: List[Tuple[str, str]] = []
    page_docs: List[Tuple[str, str]] = []          # (zip name, xhtml)
    images: List[Tuple[str, str]] = []             # (zip name, source path)

    for i, (img_path, alt) in enumerate(pages):
        img_name = f"images/page_{i + 1:05d}.jpg"
        doc_name = f"page_{i + 1:05d}.xhtml"
        props = ' properties="cover-image"' if i == 0 else ""
        manifest.append(f'    <item id="img{i + 1}" href="{img_name}" '
                        f'media-type="image/jpeg"{props}/>')
        manifest.append(f'    <item id="pg{i + 1}" href="{doc_name}" '
                        f'media-type="application/xhtml+xml"/>')
        spine.append(f'    <itemref idref="pg{i + 1}"/>')
        label = f"Page {i + 1}"
        if i % max(1, toc_every) == 0:
            links.append((doc_name, label))
        page_docs.append((doc_name, _page_xhtml(
            img_name, alt or label, language, f"{title} - {label}",
            viewport if fixed_layout else None)))
        images.append((img_name, img_path))

    meta = [
        f'    <dc:identifier id="bookid">{xml_escape(identifier)}</dc:identifier>',
        f'    <dc:title>{xml_escape(title)}</dc:title>',
        f'    <dc:language>{xml_escape(language)}</dc:language>',
        f'    <meta property="dcterms:modified">{stamp}</meta>',
        '    <meta name="cover" content="img1"/>',
    ]
    if creator:
        meta.append(f'    <dc:creator>{xml_escape(creator)}</dc:creator>')
    if fixed_layout:
        vw, vh = viewport
        meta += [
            '    <meta property="rendition:layout">pre-paginated</meta>',
            '    <meta property="rendition:spread">none</meta>',
            '    <meta property="rendition:orientation">portrait</meta>',
            # Kindle KF8 fixed-layout hint (harmless elsewhere).
            f'    <meta name="original-resolution" content="{vw}x{vh}"/>',
            '    <meta name="fixed-layout" content="true"/>',
        ]

    opf = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        'unique-identifier="bookid" '
        'prefix="rendition: http://www.idpf.org/vocab/rendition/#">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        + "\n".join(meta) + "\n"
        '  </metadata>\n'
        '  <manifest>\n'
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
        'properties="nav"/>\n'
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n'
        '    <item id="css" href="style.css" media-type="text/css"/>\n'
        + "\n".join(manifest) + "\n"
        '  </manifest>\n'
        '  <spine toc="ncx">\n'
        + "\n".join(spine) + "\n"
        '  </spine>\n'
        '</package>\n')

    tmp = out_path + ".part"
    with zipfile.ZipFile(tmp, "w") as zf:
        # The mimetype entry must be first and stored uncompressed (OCF spec).
        zf.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip",
                    compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", _CONTAINER,
                    compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/content.opf", opf, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/nav.xhtml", _nav_xhtml(title, language, links),
                    compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/toc.ncx", _ncx(identifier, title, links),
                    compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/style.css", css, compress_type=zipfile.ZIP_DEFLATED)
        for name, xhtml in page_docs:
            zf.writestr(f"OEBPS/{name}", xhtml, compress_type=zipfile.ZIP_DEFLATED)
        for name, src in images:
            # JPEGs barely deflate, but a few percent is free.
            zf.write(src, f"OEBPS/{name}", compress_type=zipfile.ZIP_DEFLATED)
    os.replace(tmp, out_path)
