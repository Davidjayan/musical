"""Make Verovio's music font visible to cairo when writing PDFs.

Verovio draws noteheads and staves as SVG paths, but a handful of glyphs -- the
note in a metronome mark, dynamics, ornaments -- are emitted as text in the
SMuFL font 'Leipzig', which it embeds in the SVG as a WOFF2 @font-face.
Browsers honour that; cairo does not, and renders those glyphs as empty boxes.

So we pull the font out of a throwaway render once, convert it to TTF, and
publish it through a private fontconfig file that only this process uses. No
system font directories are touched.
"""

from __future__ import annotations

import base64
import io
import logging
import os
import re
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

FONT_FAMILY = "Leipzig"

_FONT_FACE_RE = re.compile(
    r"@font-face\s*\{[^}]*?base64,([A-Za-z0-9+/=\s]+)\)", re.DOTALL
)

_PROBE_MUSICXML = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE score-partwise PUBLIC "-//Recordare//DTD MusicXML 3.1 Partwise//EN"
  "http://www.musicxml.org/dtds/partwise.dtd">
<score-partwise version="3.1">
  <part-list><score-part id="P1"><part-name>P</part-name></score-part></part-list>
  <part id="P1"><measure number="1">
    <attributes><divisions>1</divisions>
      <key><fifths>0</fifths></key>
      <time><beats>4</beats><beat-type>4</beat-type></time>
      <clef><sign>G</sign><line>2</line></clef>
    </attributes>
    <direction placement="above"><direction-type>
      <metronome><beat-unit>quarter</beat-unit><per-minute>120</per-minute></metronome>
    </direction-type></direction>
    <note><pitch><step>C</step><octave>4</octave></pitch>
      <duration>4</duration><type>whole</type></note>
  </measure></part>
</score-partwise>
"""

_FONTCONFIG_TEMPLATE = """<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>
  <dir>{font_dir}</dir>
  <cachedir>{cache_dir}</cachedir>
</fontconfig>
"""

_ready = False


def _extract_font(dest: Path) -> bool:
    """Render a probe score and recover the embedded music font as TTF."""
    try:
        from fontTools.ttLib import TTFont

        from .sheet import new_toolkit

        tk = new_toolkit({"pageWidth": 1200, "pageHeight": 800, "scale": 40})
        if not tk.loadData(_PROBE_MUSICXML):
            log.warning("font probe score failed to load")
            return False

        match = _FONT_FACE_RE.search(tk.renderToSVG(1))
        if match is None:
            log.info("verovio emitted no embedded font; nothing to install")
            return False

        raw = base64.b64decode(re.sub(r"\s", "", match.group(1)))
        font = TTFont(io.BytesIO(raw))
        font.flavor = None  # strip WOFF2 compression -> plain TTF
        font.save(str(dest))
        return True
    except Exception:
        log.exception("could not extract the music font")
        return False


def ensure_music_font(cache_root: Path) -> bool:
    """Install the music font for this process. Safe to call repeatedly."""
    global _ready
    if _ready:
        return True

    # fontconfig needs an absolute path; a relative one silently disables it.
    cache_root = Path(cache_root).resolve()
    font_dir = cache_root / "fonts"
    cache_dir = cache_root / "fontconfig-cache"
    font_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    ttf = font_dir / f"{FONT_FAMILY}.ttf"
    if not ttf.exists() and not _extract_font(ttf):
        return False

    conf = cache_root / "fonts.conf"
    conf.write_text(
        _FONTCONFIG_TEMPLATE.format(font_dir=font_dir, cache_dir=cache_dir),
        encoding="utf-8",
    )
    os.environ["FONTCONFIG_FILE"] = str(conf)

    # Prime the cache so the first PDF isn't the one that pays for it.
    try:
        subprocess.run(
            ["fc-cache", "-f", str(font_dir)],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except Exception:
        pass  # fontconfig will build the cache on demand

    _ready = True
    log.info("music font ready at %s", ttf)
    return True
