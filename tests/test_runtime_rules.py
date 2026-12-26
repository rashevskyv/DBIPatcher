"""Run the injected loader and matchers (pfxsfx, ctor_exact) of patched DBI 905/912 builds in Unicorn and
compare them with the Python model of the rules in tools/porting/emu_runtime.py: no second
pass over a translation, word-boundary prefix/suffix hits, prefix-of-translation extension."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "vendor"))
sys.path.insert(0, str(ROOT / "tools" / "porting"))

from dbi_translate import VERSIONS, patch_nro  # noqa: E402

sys.path.insert(0, str(ROOT / "scripts"))
import build_translation_bin as bsb  # noqa: E402

try:
    import emu_runtime  # noqa: E402  (needs unicorn)
except ImportError:
    emu_runtime = None

NRO = {"905": os.environ.get("DBI_905_NRO"), "912": os.environ.get("DBI_912_NRO"),
       "920": os.environ.get("DBI_920_NRO"), "921": os.environ.get("DBI_921_NRO")}


def build_table(td: str, fmt: int) -> bytes:
    out = Path(td) / f"translation_v{fmt}.bin"
    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_translation_bin.py"),
                    "--format", str(fmt), str(ROOT / "translations" / "ua.csv"), "-o", str(out)],
                   check=True, capture_output=True)
    return out.read_bytes()


@unittest.skipUnless(emu_runtime, "needs unicorn")
class RuntimeRulesTests(unittest.TestCase):
    def check(self, version: str, fmt: int = 3, step: int = 37) -> None:
        path = NRO[version]
        if not (path and Path(path).is_file()):
            self.skipTest(f"set DBI_{version}_NRO to a pristine DBI {version} NRO")
        v = VERSIONS[version]
        nro, report = patch_nro(v, Path(path).read_bytes())
        bases = dict(re.findall(r"(\w+)=(0x[0-9a-f]+)", report[-1]))
        with tempfile.TemporaryDirectory() as td:
            table = build_table(td, fmt)
        loader = int(bases["loader"], 16)
        self.assertTrue(emu_runtime.run_loader(nro, table, v.state, loader, v.reader_fn))
        self.assertFalse(emu_runtime.run_loader(nro, table[:-4], v.state, loader, v.reader_fn))
        _, K, V = emu_runtime.load_table_bytes(table)
        emu = emu_runtime.Emu(nro, table, v.state)
        px, ce = int(bases["pfxsfx"], 16), int(bases["ctor_exact"], 16)
        for c in emu_runtime.corpus(K, V, step=step):
            with self.subTest(pfxsfx=c[:40]):
                self.assertEqual(emu.pfxsfx(px, c), emu_runtime.model_pfxsfx(K, V, c))
        ln = int(bases["lines"], 16)
        for c in emu_runtime.lines_corpus(K, V, step=step):
            with self.subTest(lines=c[:40]):
                self.assertEqual(emu.pfxsfx(ln, c), emu_runtime.model_lines(K, V, c))
        for buf, n in emu_runtime.ctor_corpus(K, V, step=step):
            with self.subTest(ctor=buf[:n][:40]):
                self.assertEqual(emu.ctor(ce, buf, n), emu_runtime.model_ctor(K, V, buf, n))
        # the console bugs this rule set fixes
        self.assertEqual(emu.pfxsfx(px, "Дампити на SD-карту".encode()), "Дампити на SD-карту".encode())
        self.assertEqual(emu.ctor(ce, "Видалити".encode() + b"\0", 14), "Видалити".encode())
        # issue #29: a translation shorter than the Russian length, copied with its NUL and a
        # stale UTF-8 continuation byte, is cut at the NUL
        self.assertEqual(emu.ctor(ce, "Так".encode() + b"\0\x9f\x00", 8), "Так".encode())
        self.assertEqual(emu.ctor(ce, b"ab\0\x9f", 4), b"ab\0\x9f")   # not a translation
        # a panel line ending in a number: "... ({})" key, the number goes into the translation
        line = "Общее время игры      : - (2)".encode()
        self.assertEqual(emu.ctor(ce, line, len(line)), "Загальний час гри : - (2)".encode())
        # issue #39: DBI writes the storage tag and the MTP line as one string
        self.assertEqual(
            emu.pfxsfx(ln, "[5: SD Card install]\nСоздание объекта: /Game [0100].nsp".encode()),
            "[5: SD Card install]\nСтворення об'єкта: /Game [0100].nsp".encode())
        self.assertEqual(
            emu.pfxsfx(ln, "a.nca \x1b[31;1m[ПЕРЕДАЧА ПРЕРВАНА]\x1b[37;1m\nx: 1".encode()),
            "a.nca \x1b[31;1m[ПЕРЕДАЧУ ПЕРЕРВАНО]\x1b[37;1m\nx: 1".encode())
        # an exact hit after a skipped ESC keeps the ESC: "[31;1m" must not be drawn as text
        self.assertEqual(emu.pfxsfx(px, "\x1b[31;1mОтсутствуют ES сигпатчи!\x1b[37;1m".encode()),
                         "\x1b[31;1mВідсутні ES сігпатчі!\x1b[37;1m".encode())

    def test_921_glyph_overlay(self) -> None:
        path = NRO["921"]
        if not (path and Path(path).is_file()):
            self.skipTest("set DBI_921_NRO to a pristine DBI 921 NRO")
        v = VERSIONS["921"]
        nro, report = patch_nro(v, Path(path).read_bytes())
        bases = dict(re.findall(r"(\w+)=(0x[0-9a-f]+)", report[-1]))
        glyphs = {0xE100 + i: bytes([i % 251 + 1]) * 32 for i in range(40)}
        glyphs[0xE200] = b"\x07" * 32                                  # a second run
        with tempfile.TemporaryDirectory() as td:
            pairs = [(b"\xd0\x9a", b"x")]
            table = bsb.build_table(pairs, 3, glyphs)[0]
            plain = bsb.build_table(pairs, 3)[0]
        font = bytes(range(256)) * 8192                                # 2 MiB
        out = emu_runtime.run_font_init(nro, table, v, int(bases["font_init"], 16), font)
        want = bytearray(font)
        for cp, g in glyphs.items():
            want[cp * 32:cp * 32 + 32] = g
        self.assertEqual(out[:len(font)], bytes(want))
        self.assertEqual(out[len(font):], b"\xaa" * 64)                # nothing past the font
        # no glyph section: the font is copied as it is
        out = emu_runtime.run_font_init(nro, plain, v, int(bases["font_init"], 16), font)
        self.assertEqual(out[:len(font)], font)
        # truncated and corrupt sections: font copied, nothing written beyond the table
        off = int.from_bytes(table[0x1C:0x20], "little")
        for bad in (table[:off + 20], table[:off + 8 + 8 + 100]):
            out = emu_runtime.run_font_init(nro, bad, v, int(bases["font_init"], 16), font)
            self.assertEqual(out[:0xE100 * 32], font[:0xE100 * 32])
            self.assertEqual(out[0xE100 * 32 + 32 * 5:len(font)], font[0xE100 * 32 + 32 * 5:])
        # the loader accepts a table with a glyph section and applies it
        ok, buf = emu_runtime.run_loader(nro, table, v.state, int(bases["loader"], 16), v.reader_fn, v.font_buf)
        self.assertTrue(ok)
        self.assertEqual(buf[0xE100 * 32:0xE100 * 32 + 32], glyphs[0xE100])
        self.assertTrue(emu_runtime.run_loader(nro, plain, v.state, int(bases["loader"], 16), v.reader_fn))
        # a cut-off glyph section loads, but the cut run is skipped; a cut-off index is refused
        ok, buf = emu_runtime.run_loader(nro, table[:-4], v.state, int(bases["loader"], 16), v.reader_fn, v.font_buf)
        self.assertTrue(ok)
        self.assertEqual(buf[0xE100 * 32:0xE100 * 32 + 32], glyphs[0xE100])
        self.assertEqual(buf[0xE200 * 32:0xE200 * 32 + 32], bytes(32))
        self.assertFalse(emu_runtime.run_loader(nro, table[:off - 4], v.state, int(bases["loader"], 16), v.reader_fn))

    def test_912(self) -> None:
        self.check("912")

    def test_920(self) -> None:
        self.check("920")

    def test_921(self) -> None:
        self.check("921")

    def test_912_plain_table(self) -> None:
        # version-2 tables (no hash index) still load and match the same way
        self.check("912", fmt=2, step=97)

    def test_905(self) -> None:
        self.check("905")


if __name__ == "__main__":
    unittest.main()
