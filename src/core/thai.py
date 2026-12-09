"""Stack Thai vowel and tone marks on their consonant.

DBI draws one codepoint per cell, so a combining mark gets a cell of its own. Each consonant+marks
cluster therefore gets a Private Use codepoint. The translation.bin builder writes that codepoint
in place of the cluster and adds the stacked glyph to the table (a glyph section), which the
patched DBI.nro copies into its font.
"""

from __future__ import annotations

import re

GLYPH_SIZE = 32
BASE = 0xE100  # first Private Use codepoint; the clusters take BASE .. BASE + len(CLUSTERS) - 1

_VOWELS = "ัิีึืุู"
_TONES = "่้๊๋"
_NIKHAHIT = "ํ"  # the ring of sara am
# Not every consonant x vowel x tone product: the full one does not fit the compressed font slot.
MARKS = (
    list(_VOWELS + "็" + _TONES + "์" + _NIKHAHIT)
    + [mark + tone for mark in _VOWELS + _NIKHAHIT for tone in _TONES]
    + ["ิ์", "ุ์"]
)
CLUSTERS = [chr(consonant) + mark for consonant in range(0x0E01, 0x0E2F) for mark in MARKS]
_CODES = {cluster: chr(BASE + i) for i, cluster in enumerate(CLUSTERS)}
_CLUSTER_RE = re.compile(
    "[ก-ฮ](?:%s)" % "|".join(sorted(MARKS, key=len, reverse=True))
)
# Sara am is a ring over the consonant (under any tone) followed by sara aa.
_SARA_AM_RE = re.compile("([ก-ฮ])([%s]?)ำ" % _TONES)
# Column padding: a run of spaces, or the single space before a colon.
_PADDING_RE = re.compile(r"( {2,}| (?=:))")


def compose_thai(text: str) -> str:
    """Replace clusters with their codepoint. Freed cells go to the next padding, so columns stay."""
    lines = text.split("\n")
    for n, line in enumerate(lines):
        parts = _PADDING_RE.split(line)  # text, padding, text, ...
        for i in range(0, len(parts), 2):
            split = _SARA_AM_RE.sub("\\1\u0e4d\\2\u0e32", parts[i])
            composed = _CLUSTER_RE.sub(lambda m: _CODES[m[0]], split)
            if i + 1 < len(parts):
                parts[i + 1] += " " * (len(parts[i]) - len(composed))
            parts[i] = composed
        lines[n] = "".join(parts)
    return "\n".join(lines)


def cluster_glyphs(font: bytes) -> dict[int, bytes]:
    """The glyph of every cluster, {codepoint: 32 bytes}: DBI's consonant and mark bitmaps
    overlaid. translation_th.bin carries them; the patched DBI.nro copies them into its font."""
    glyphs = {}
    for i, cluster in enumerate(CLUSTERS):
        glyph = 0
        for char in cluster:
            start = ord(char) * GLYPH_SIZE
            bits = int.from_bytes(font[start : start + GLYPH_SIZE], "little")
            if char == _NIKHAHIT:
                bits <<= 32  # two rows down, from the tone row to the vowel row
            glyph |= bits
        glyphs[BASE + i] = (glyph & ((1 << 8 * GLYPH_SIZE) - 1)).to_bytes(GLYPH_SIZE, "little")
    return glyphs
