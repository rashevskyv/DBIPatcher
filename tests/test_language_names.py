"""Every language code has a human-readable name, and the release notes list them all."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.main import build_supported_languages_list  # noqa: E402


class LanguageNamesTests(unittest.TestCase):
    def test_names_are_words_not_codes(self) -> None:
        langs = json.loads((ROOT / "data" / "languages.json").read_text(encoding="utf-8"))
        for code, name in langs.items():
            self.assertGreater(len(name), 3, code)
            self.assertNotEqual(name.lower(), code.lower(), code)

    def test_release_list_covers_every_language(self) -> None:
        langs = json.loads((ROOT / "data" / "languages.json").read_text(encoding="utf-8"))
        text = build_supported_languages_list()
        for code, name in langs.items():
            self.assertIn(f"**{code.upper()}** — {name}", text)


if __name__ == "__main__":
    unittest.main()
