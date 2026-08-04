"""MusicXML -> engraved SVG pages -> PDF.

Verovio does the engraving in-process, so there is no MuseScore/LilyPond
dependency. cairosvg rasterises each page to PDF and pypdf staples them
together.
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

log = logging.getLogger(__name__)

# Verovio page units are 1/10 mm, so A4 (210x297mm) is 2100x2970.
A4_WIDTH = 2100
A4_HEIGHT = 2970

VEROVIO_OPTIONS = {
    "pageWidth": A4_WIDTH,
    "pageHeight": A4_HEIGHT,
    "pageMarginTop": 100,
    "pageMarginBottom": 100,
    "pageMarginLeft": 100,
    "pageMarginRight": 100,
    "scale": 50,
    "adjustPageHeight": False,
    "breaks": "auto",
    "header": "auto",
    "footer": "none",
    "svgViewBox": True,
    "spacingStaff": 8,
    "spacingSystem": 10,
}


def verovio_resource_path() -> str:
    """Directory of fonts and glyph metrics bundled with the verovio wheel."""
    import verovio

    return str(Path(verovio.__file__).resolve().parent / "data")


def new_toolkit(options: dict | None = None):
    """A toolkit that works on any thread.

    Verovio initialises its font tables per thread, and the automatic lookup
    only succeeds on the main one - a toolkit built inside a worker silently
    fails to load any input. Deferring font init and pointing the toolkit at
    the bundled resources explicitly makes it thread-safe to construct.
    """
    import verovio

    tk = verovio.toolkit(False)
    tk.setResourcePath(verovio_resource_path())
    tk.setOptions(options if options is not None else VEROVIO_OPTIONS)
    return tk


def render_svg_pages(
    musicxml_path: Path,
    out_dir: Path,
    *,
    prefix: str = "sheet-page",
    options: dict | None = None,
) -> list[Path]:
    tk = new_toolkit(options or VEROVIO_OPTIONS)
    if not tk.loadFile(str(musicxml_path)):
        raise ValueError("Verovio could not read the generated MusicXML.")

    page_count = tk.getPageCount()
    if page_count < 1:
        raise ValueError("The engraver produced an empty score.")

    paths: list[Path] = []
    for page in range(1, page_count + 1):
        svg = tk.renderToSVG(page)
        dest = out_dir / f"{prefix}-{page:02d}.svg"
        dest.write_text(svg, encoding="utf-8")
        paths.append(dest)
    return paths


def svg_pages_to_pdf(svg_paths: list[Path], dest: Path) -> Path:
    import cairosvg
    from pypdf import PdfWriter

    if not svg_paths:
        raise ValueError("No engraved pages to write to PDF.")

    writer = PdfWriter()
    for svg_path in svg_paths:
        buf = io.BytesIO()
        cairosvg.svg2pdf(
            url=str(svg_path),
            write_to=buf,
            # A4 at 96 dpi, matching the physical page verovio laid out.
            output_width=794,
            output_height=1123,
        )
        buf.seek(0)
        writer.append(buf)

    with open(dest, "wb") as fh:
        writer.write(fh)
    writer.close()
    return dest


def engrave(musicxml_path: Path, out_dir: Path, pdf_name: str = "sheet.pdf"):
    """Engrave twice: full A4 pages for print, cropped ones for the browser.

    Returns (pdf_path, screen_svg_paths).
    """
    print_pages = render_svg_pages(musicxml_path, out_dir, prefix="print-page")
    pdf_path = svg_pages_to_pdf(print_pages, out_dir / pdf_name)
    for page in print_pages:
        page.unlink(missing_ok=True)

    # On screen there is no paper to fill, so crop each page to its music
    # instead of showing a screenful of blank stave-less A4. Only the crop may
    # differ from the print options - changing anything that affects layout
    # would repaginate, and the viewer would stop matching the PDF.
    screen_options = dict(VEROVIO_OPTIONS)
    screen_options["adjustPageHeight"] = True
    screen_pages = render_svg_pages(
        musicxml_path, out_dir, prefix="sheet-page", options=screen_options
    )

    if len(screen_pages) != len(print_pages):
        log.warning(
            "screen render paginated differently (%d vs %d pages)",
            len(screen_pages), len(print_pages),
        )
    return pdf_path, screen_pages
