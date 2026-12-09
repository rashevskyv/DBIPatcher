"""DBI Translation Pipeline.

Usage:
    python -m src.main sync        — sync ua.csv into dictionary.xlsx
    python -m src.main translate   — translate missing cells via AI
    python -m src.main shadok      — localize Shadok parody block via AI
    python -m src.main validate    — validate all translations
    python -m src.main export      — export per-language CSVs
    python -m src.main build       — build .bin files from CSVs
    python -m src.main all         — run full pipeline
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import shutil
import sys
import time
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Force stdout to UTF-8 on Windows
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding='utf-8')

import openpyxl

from src.core.text_utils import tokenize, detokenize, normalize_tokens_out, visual_length, normalize_fullwidth
from src.core.validator import validate
from src.core import ai_client
from src.core.ai_client import translate_batch, refine, init_session, init_session_shadok, translate_shadok_block
from src.core.errors import ExportError

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
DICT_PATH = DATA_DIR / "dictionary.xlsx"
UA_CSV = DATA_DIR / "ua.csv"
LANG_JSON = DATA_DIR / "languages.json"
OUTPUT_DIR = ROOT / "output"
TRANSLATIONS_DIR = ROOT / "translations"
DIST_DIR = ROOT / "dist"
BUILD_SCRIPT = ROOT / "scripts" / "build_translation_bin.py"

SHEET_NAME = "Translations"
META_SHEET = "Metadata"

BLOCK_JSON = DATA_DIR / "blocks.json"
SHADOK_JSON = DATA_DIR / "shadok.json"

DEFAULT_MIN_TRANSLATION_SIZE = 330_000  # ~322 KB (half of min valid ~661 KB)
MIN_CORRUPT_THRESHOLD = 100 * 1024      # Under 100 KB is definitely corrupted

def find_dbi_version_row(ws, col_map) -> int:
    """Find the row that likely contains the pure 3-4 digit version number."""
    import re as _re
    for row in range(2, min(50, ws.max_row + 1)):
        val = str(ws.cell(row, col_map["Original"]).value or "").strip()
        if _re.match(r"^\d{3,4}$", val):
            return row
    return 9  # fallback


def load_shadok_config() -> dict | None:
    """Load shadok.json config. Returns None if not found."""
    if not SHADOK_JSON.exists():
        return None
    with SHADOK_JSON.open("r", encoding="utf-8") as f:
        return json.load(f)


def get_shadok_target_langs() -> list[str]:
    """Return all languages.json codes except ru."""
    return [lc for lc in load_languages() if lc != "ru"]


def resolve_shadok_mapping_rows(
    ws,
    col_map: dict,
    mapping: list[dict],
) -> list[tuple[int, str, str]]:
    """Resolve mapping items to workbook rows by exact Original==orig (strip-consistent).

    Returns ordered (row_idx, orig, new). Raises ValueError on missing/duplicate orig.
    Does not match by new and does not rewrite Original.
    """
    if "Original" not in col_map:
        raise ValueError("Workbook missing Original column")

    by_orig: dict[str, list[int]] = {}
    for row in range(2, ws.max_row + 1):
        val = ws.cell(row, col_map["Original"]).value
        if val is None:
            continue
        key = str(val).strip()
        if not key:
            continue
        by_orig.setdefault(key, []).append(row)

    resolved: list[tuple[int, str, str]] = []
    for i, item in enumerate(mapping):
        orig = item["orig"]
        new = item["new"]
        key = str(orig).strip()
        rows = by_orig.get(key, [])
        if not rows:
            raise ValueError(
                f"Shadok mapping[{i}] orig not found in workbook: {orig[:80]!r}"
            )
        if len(rows) > 1:
            raise ValueError(
                f"Shadok mapping[{i}] orig matches multiple rows {rows}: {orig[:80]!r}"
            )
        resolved.append((rows[0], orig, new))
    return resolved


# Intentional blank Shadok cell: shows empty on screen but is a real translation
# entry so export/bin do not fall back to Russian Original.
SHADOK_BLANK_CELL = " "


def parse_and_validate_shadok_block(
    translated_text: str,
    max_lines: int,
    max_line_length: int,
) -> list[str]:
    """Validate a reflowed Shadok screen block against the screen budget.

    Screen height budget is ``max_lines`` (default 35). Fewer lines is OK.
    More than ``max_lines`` is a hard fail (overflow).
    Non-blank lines must have visual_length <= ``max_line_length`` (width, 39).
    Blank lines are allowed (e.g. spacer after the author attribution).
    No truncation/repair here.
    """
    if translated_text is None:
        raise ValueError("translated_text is None")
    lines = [ln.rstrip("\r") for ln in str(translated_text).split("\n")]
    # Drop a single trailing empty from a final \\n only (keep interior blank rows)
    if len(lines) > 1 and lines[-1] == "":
        lines = lines[:-1]
    if len(lines) < 1:
        raise ValueError("Expected at least 1 line, got 0")
    if len(lines) > max_lines:
        raise ValueError(
            f"Expected at most {max_lines} lines (screen height budget), got {len(lines)}"
        )
    if not any(line.strip() for line in lines):
        raise ValueError("Shadok block has no non-empty content lines")
    for i, line in enumerate(lines):
        if not line.strip():
            continue  # intentional blank screen row
        vl = visual_length(line)
        if vl > max_line_length:
            raise ValueError(
                f"Line {i + 1} visual_length {vl} > {max_line_length}: {line[:60]!r}"
            )
    return lines


def normalize_shadok_cell(line: str) -> str:
    """Store blank visual rows as SHADOK_BLANK_CELL so RU original cannot leak."""
    if line is None or not str(line).strip():
        return SHADOK_BLANK_CELL
    return str(line)


def pad_shadok_lines_to_mapping(lines: list[str], mapping_count: int) -> list[str]:
    """Pad a short block to mapping_count slots with blank cells (no RU fallback)."""
    normalized = [normalize_shadok_cell(line) for line in lines]
    if len(normalized) > mapping_count:
        raise ValueError(
            f"Cannot pad: {len(normalized)} lines exceeds mapping size {mapping_count}"
        )
    if len(normalized) == mapping_count:
        return normalized
    return normalized + [SHADOK_BLANK_CELL] * (mapping_count - len(normalized))


def expand_shadok_visual_lines(text: str) -> list[str]:
    """Split a workbook cell into visual screen lines ([[LF]] / \\n / real newline)."""
    if text is None:
        return []
    s = str(text).replace("[[LF]]", "\n").replace("\\n", "\n")
    parts = [ln.rstrip("\r") for ln in s.split("\n")]
    if len(parts) > 1 and parts[-1] == "":
        parts = parts[:-1]
    return parts


def fit_shadok_lines_to_slots(
    lines: list[str],
    slot_count: int,
    max_line_length: int,
) -> list[str]:
    """Fit validated screen lines into ``slot_count`` workbook keys (usually 33).

    Fewer lines → pad trailing slots with a space.
    More lines (still within screen height) → keep slots 1..slot_count-1 as-is and
    pack the remainder into the last slot joined by ``[[LF]]`` so export/tokenizer
    emit real line breaks while the physical screen still has room (up to max_lines).
    """
    del max_line_length  # width already enforced per visual line before fit
    if len(lines) <= slot_count:
        return pad_shadok_lines_to_mapping(lines, slot_count)
    head = [normalize_shadok_cell(line) for line in lines[: slot_count - 1]]
    tail = [normalize_shadok_cell(line) for line in lines[slot_count - 1 :]]
    # Workbook stores [[LF]]; export detokenize → \n for the bin builder
    last = "[[LF]]".join(tail)
    return head + [last]


def build_shadok_exclusion_rows(ws, col_map: dict, mapping: list[dict]) -> set[int]:
    """Rows to exclude from general translate/align/structural validate.

    Prefers strict unique resolve. On missing/duplicate mapping, falls back to
    skipping every Original that matches any mapping orig (never matches by new).
    """
    try:
        resolved = resolve_shadok_mapping_rows(ws, col_map, mapping)
        return {row_idx for row_idx, _, _ in resolved}
    except ValueError:
        orig_keys = {str(item["orig"]).strip() for item in mapping}
        rows: set[int] = set()
        if "Original" not in col_map:
            return rows
        for row in range(2, ws.max_row + 1):
            val = ws.cell(row, col_map["Original"]).value
            if val is None:
                continue
            if str(val).strip() in orig_keys:
                rows.add(row)
        return rows


def get_nro_version() -> str | None:
    """Extract DBI version from patched NRO filename (e.g. DBI.892.ru_patched.nro -> '892').
    Returns the highest version number found from *_patched.nro files."""
    import re as _re
    versions = []
    for nro_file in ROOT.glob("DBI.*.nro"):
        if "debug" in nro_file.name.lower():
            continue
        match = _re.search(r'DBI\.(\d+)\.', nro_file.name)
        if match and nro_file.name.endswith("_patched.nro"):
            versions.append(int(match.group(1)))

    if versions:
        return str(max(versions))
    return None


def get_patched_nro_path() -> Path | None:
    """Get the path to the latest patched NRO file."""
    import re as _re
    nro_files = [f for f in ROOT.glob("DBI.*.nro") if f.name.endswith("_patched.nro") and "debug" not in f.name.lower()]
    if not nro_files:
        return None

    def extract_version(nro_path):
        match = _re.search(r'DBI\.(\d+)\.', nro_path.name)
        return int(match.group(1)) if match else 0

    return max(nro_files, key=extract_version)


THAI_FONT = ROOT / "data" / "fonts" / "thai-tahoma-mitr-16x16.bdf"


def bin_build_cmd(lc: str, csv_path: Path, bin_path: Path) -> list[str]:
    """Command that builds one translation.bin. Thai also carries its 16x16 font (consonants and
    stacked vowel/tone clusters), which the patched DBI.nro copies into its own font."""
    cmd = [sys.executable, str(BUILD_SCRIPT), str(csv_path), "-o", str(bin_path)]
    if lc == "th":
        cmd += ["--glyphs", str(THAI_FONT)]
    return cmd

# ── helpers ──────────────────────────────────────────────────────────

def load_languages() -> dict[str, str]:
    with LANG_JSON.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_blocks() -> dict[str, list[str]]:
    if not BLOCK_JSON.exists():
        return {}
    with BLOCK_JSON.open("r", encoding="utf-8") as f:
        return json.load(f)


def open_or_create_workbook() -> openpyxl.Workbook:
    if DICT_PATH.exists():
        return openpyxl.load_workbook(DICT_PATH)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = SHEET_NAME
    meta = wb.create_sheet(META_SHEET)
    meta["A1"] = "version"
    meta["B1"] = "0.0.0"
    meta["A2"] = "updated"
    meta["B2"] = ""
    return wb


def get_version(wb: openpyxl.Workbook) -> str:
    meta = wb[META_SHEET]
    return str(meta["B1"].value or "0.0.0")


def bump_version(wb: openpyxl.Workbook) -> str:
    meta = wb[META_SHEET]
    ver = str(meta["B1"].value or "0.0.0")
    parts = ver.split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    new_ver = ".".join(parts)
    meta["B1"] = new_ver
    from datetime import datetime, timezone
    meta["B2"] = datetime.now(timezone.utc).isoformat()
    return new_ver


def save_workbook(wb: openpyxl.Workbook) -> None:
    DICT_PATH.parent.mkdir(parents=True, exist_ok=True)
    max_retries = 10
    for attempt in range(max_retries):
        try:
            wb.save(DICT_PATH)
            return
        except PermissionError:
            if attempt < max_retries - 1:
                print(f"\n  [!] File '{DICT_PATH.name}' is locked (likely open in Excel).")
                print(f"      PLEASE CLOSE IT! Retrying in 3s... ({attempt + 1}/{max_retries})")
                time.sleep(3)
            else:
                print(f"\n  [CRITICAL] Could not save '{DICT_PATH.name}' after {max_retries} attempts.")
                raise


def sanitize_string(s: str | None) -> str:
    """Remove illegal control characters that openpyxl cannot handle."""
    if s is None:
        return ""
    s = str(s)
    # Remove control characters except \n, \r, \t
    return re.sub(r'[\x00-\x08\x0b-\x0c\x0e-\x1f]', '', s)

# ── translate ────────────────────────────────────────────────────────

def wrap_text(text: str, max_chars: int, lang_code: str) -> list[str]:
    """Wrap text into lines, with special handling for CJK width."""
    # Heuristic for wider CJK characters as requested by user
    effective_max = max_chars
    # Japanese (jp), Korean (kr), Chinese (zh/zhcn/zhtw)
    if lang_code.lower() in ["zhcn", "zhtw", "jp", "kr", "zh"]:
        # "1.5 times smaller"
        effective_max = int(max_chars / 1.5)

    import textwrap
    # replace_whitespace=True converts all tabs/newlines into spaces before wrapping
    lines = textwrap.wrap(text, width=effective_max, break_long_words=True, replace_whitespace=True)
    return lines


def get_translate_workers() -> int:
    """Parse and validate DBI_TRANSLATE_WORKERS environment variable."""
    raw_val = os.environ.get("DBI_TRANSLATE_WORKERS", "4").strip()
    try:
        workers = int(raw_val)
    except ValueError:
        raise ValueError(
            f"Invalid DBI_TRANSLATE_WORKERS value: {raw_val!r}. Expected an integer between 1 and 8."
        )
    if not (1 <= workers <= 8):
        raise ValueError(
            f"Invalid DBI_TRANSLATE_WORKERS value: {workers}. Must be between 1 and 8 (inclusive)."
        )
    return workers


@dataclass
class RowTranslationResult:
    row_id: int
    original: str
    missing: list[str]
    accepted_translations: dict[str, str] = field(default_factory=dict)
    failed_langs: list[str] = field(default_factory=list)
    cyrillic_count: int = 0
    is_skipped_cyrillic: bool = False
    refine_attempts: int = 0
    error_message: Optional[str] = None


def _process_row_translation(row_id: int, original: str, missing: list[str]) -> RowTranslationResult:
    """Pure worker function: performs AI translation, validation, and refine loops for a single row.

    Does NOT touch worksheet or save workbook.
    """
    result = RowTranslationResult(row_id=row_id, original=original, missing=list(missing))

    # Check Cyrillic characters count
    cyrillic_count = len(re.findall(r'[а-яА-ЯёЁіІїЇєЄґҐ]', original))
    result.cyrillic_count = cyrillic_count

    if cyrillic_count < 2:
        result.is_skipped_cyrillic = True
        for lc in missing:
            translation = original
            if re.search(r'\bru\b', original, re.IGNORECASE):
                translation = re.sub(r'\bru\b', lc, original, flags=re.IGNORECASE)
            result.accepted_translations[lc] = translation
        return result

    # Call AI batch translation
    try:
        translations = translate_batch(original, missing, row_id=row_id)
    except Exception as e:
        result.error_message = str(e)
        result.failed_langs = list(missing)
        return result

    # Normalize tokens and full-width chars
    for lc in list(translations.keys()):
        translations[lc] = normalize_fullwidth(normalize_tokens_out(translations.get(lc, "")))

    # Validate + Refine loop
    MAX_REFINE_ATTEMPTS = 3
    for attempt in range(MAX_REFINE_ATTEMPTS):
        errors = []
        for lc in missing:
            translation = translations.get(lc, "")
            if not translation:
                errors.append((lc, "Translation is empty"))
                continue
            ok, msg = validate(original, translation, lc)
            if not ok:
                errors.append((lc, msg))

        if not errors:
            break

        result.refine_attempts = attempt + 1
        if attempt < MAX_REFINE_ATTEMPTS - 1:
            error_lines = "\n".join(f"- {lc}: {msg}" for lc, msg in errors)
            correction = (
                f"The following translations have errors:\n"
                f"{error_lines}\n\n"
                f"Please fix them. Source text: \"{original}\""
            )
            try:
                refined = refine(
                    correction=correction,
                    target_langs=missing,
                    row_id=row_id,
                    original=original,
                    current_translations=translations,
                    validation_errors=errors,
                )
                for lc in list(refined.keys()):
                    refined[lc] = normalize_fullwidth(normalize_tokens_out(refined.get(lc, "")))
                translations.update(refined)
            except Exception:
                break

    # Categorize accepted vs failed
    failed_langs = []
    for lc in missing:
        translation = translations.get(lc, "")
        if not translation or not translation.strip():
            failed_langs.append(lc)
            continue

        if re.search(r'\bru\b', original, re.IGNORECASE):
            translation = re.sub(r'\bru\b', lc, translation, flags=re.IGNORECASE)

        ok, msg = validate(original, translation, lc)
        if ok:
            result.accepted_translations[lc] = translation
        elif "English preservation" in msg:
            result.accepted_translations[lc] = original
        else:
            failed_langs.append(lc)

    # Retry failed languages with error context
    MAX_RETRY_ROUNDS = 3
    for retry_round in range(MAX_RETRY_ROUNDS):
        if not failed_langs:
            break

        error_details = []
        for lc in failed_langs:
            translation = translations.get(lc, "")
            _, msg = validate(original, translation, lc) if translation else (False, "empty")
            error_details.append(f"- {lc}: {msg}")

        error_context = (
            f"Retry round {retry_round + 1}. The following translations for "
            f"\"{original}\" have validation errors:\n"
            + "\n".join(error_details)
            + "\n\nPlease fix these issues. "
            f"Source text: \"{original}\""
        )

        try:
            retry_results = refine(
                correction=error_context,
                target_langs=failed_langs,
                row_id=row_id,
                original=original,
                current_translations={lc: translations.get(lc, "") for lc in failed_langs},
                validation_errors=error_details,
            )
            still_failed = []
            for lc in failed_langs:
                translation = normalize_fullwidth(normalize_tokens_out(retry_results.get(lc, "")))
                if not translation or not translation.strip():
                    still_failed.append(lc)
                    continue

                if re.search(r'\bru\b', original, re.IGNORECASE):
                    translation = re.sub(r'\bru\b', lc, translation, flags=re.IGNORECASE)

                ok, msg = validate(original, translation, lc)
                if ok:
                    result.accepted_translations[lc] = translation
                else:
                    translations[lc] = translation
                    still_failed.append(lc)
            failed_langs = still_failed
        except Exception:
            break

    result.failed_langs = failed_langs
    return result


def cmd_translate() -> None:
    """Find empty cells and translate via AI with continuous chat."""
    # Determine workers limit before starting tasks
    requested_workers = get_translate_workers()
    if ai_client.PROVIDER == "WEB2API" and requested_workers > 1:
        effective_workers = requested_workers
    else:
        effective_workers = 1

    langs = load_languages()
    wb = open_or_create_workbook()
    ws = wb[SHEET_NAME]

    force_all = "--force" in sys.argv or "-f" in sys.argv

    header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    col_map = {h: i + 1 for i, h in enumerate(header) if h}

    lang_codes = [lc for lc in langs if lc in col_map and lc != "ru"]

    # ── Phase -1: CLEANUP DUPLICATE ROWS ───────────────────────────────
    best_rows = {}
    rows_to_delete = []
    
    for row in range(2, ws.max_row + 1):
        original_val = str(ws.cell(row, col_map["Original"]).value or "")
        key = original_val
        if not key.strip():
            continue
            
        non_empty = 0
        for lc in lang_codes:
            if str(ws.cell(row, col_map[lc]).value or "").strip():
                non_empty += 1
                
        if key in best_rows:
            best_idx, best_count = best_rows[key]
            if non_empty > best_count:
                rows_to_delete.append(best_idx)
                best_rows[key] = (row, non_empty)
            else:
                rows_to_delete.append(row)
        else:
            best_rows[key] = (row, non_empty)
            
    if rows_to_delete:
        for row in sorted(rows_to_delete, reverse=True):
            ws.delete_rows(row)
        print(f"  [CLEANUP] Deleted {len(rows_to_delete)} exact duplicate rows.")
        save_workbook(wb)

    # ── Phase 0: exclude Shadok rows from general translate ───────────
    shadok_row_set: set[int] = set()
    shadok_config = load_shadok_config()
    if shadok_config:
        shadok_row_set = build_shadok_exclusion_rows(
            ws, col_map, shadok_config.get("mapping", [])
        )

    # ── Scan: count rows that need translation (excluding shadoks) ───
    rows_to_translate = []

    for row in range(2, ws.max_row + 1):
        if row in shadok_row_set:
            continue
            
        original = ws.cell(row, col_map["Original"]).value
        if not original or not str(original).strip():
            continue

        missing = []
        for lc in lang_codes:
            cell_val = ws.cell(row, col_map[lc]).value
            if not cell_val or not str(cell_val).strip():
                missing.append(lc)
            else:
                ok, msg = validate(str(original), str(cell_val), lc)
                if not ok and "English preservation" not in msg:
                    print(f"  [Row {row}][{lc}] Invalid existing translation, scheduling re-translation: {msg}")
                    missing.append(lc)
        if missing:
            rows_to_translate.append((row, original, missing))

    total_rows = len(rows_to_translate)
    total_all = ws.max_row - 1

    if total_rows == 0:
        print(f"  Nothing to translate. All {total_all} rows are complete.")
        return

    # ── Phase 1: INIT ────────────────────────────────────────────────
    print()
    print("=" * 60)
    print("  DBI TRANSLATOR")
    print("=" * 60)
    print(f"  Provider  : {ai_client.PROVIDER} (model: {ai_client.MODEL})")
    print(f"  Workers   : {effective_workers} (configured: {requested_workers})")
    print(f"  Languages : {len(lang_codes)} ({', '.join(lang_codes)})")
    print(f"  Total rows: {total_all}")
    print(f"  To translate: {total_rows} (excl. {len(shadok_row_set)} shadok rows)")
    print("-" * 60)

    init_session()

    print("-" * 60)
    print(f"  Starting translation...")
    print("=" * 60)
    print()

    # ── Phase 2: TRANSLATE ───────────────────────────────────────────
    total_translated = 0
    total_failed = 0

    def apply_row_result(idx: int, res: RowTranslationResult) -> None:
        nonlocal total_translated, total_failed
        row = res.row_id

        if res.is_skipped_cyrillic:
            for lc, translation in res.accepted_translations.items():
                ws.cell(row, col_map[lc], translation)
                total_translated += 1
            save_workbook(wb)
            print(f"    [Row {row} | {idx}/{total_rows}] Cyrillic count {res.cyrillic_count} < 2 — copied as-is.")
            return

        if res.error_message and not res.accepted_translations:
            print(f"  [Row {row} | {idx}/{total_rows}] ERROR: {res.error_message}")
            total_failed += len(res.missing)
            return

        for lc, translation in res.accepted_translations.items():
            ws.cell(row, col_map[lc], translation)
            total_translated += 1

        for lc in res.failed_langs:
            print(f"    [Row {row}][{lc}] SKIPPED (validation failed)")
            total_failed += 1

        save_workbook(wb)

        row_ok = len(res.accepted_translations)
        row_fail = len(res.failed_langs)
        status = "OK" if row_fail == 0 else f"OK:{row_ok} FAIL:{row_fail}"
        print(f"    [Row {row} | {idx}/{total_rows}] Saved. {status}")

    if effective_workers > 1:
        with ThreadPoolExecutor(max_workers=effective_workers) as executor:
            future_to_idx = {
                executor.submit(_process_row_translation, row, original, missing): (idx, row, original, missing)
                for idx, (row, original, missing) in enumerate(rows_to_translate, 1)
            }
            for future in as_completed(future_to_idx):
                idx, row, orig, miss = future_to_idx[future]
                try:
                    res = future.result()
                    apply_row_result(idx, res)
                except Exception as exc:
                    print(f"  [Worker Error at row {row} | {idx}/{total_rows}]: {exc}")
                    total_failed += len(miss)
    else:
        for idx, (row, original, missing) in enumerate(rows_to_translate, 1):
            print(f"  [Row {row} | {idx}/{total_rows}] {original[:50]}  -> {len(missing)} langs")
            res = _process_row_translation(row, original, missing)
            apply_row_result(idx, res)

    # ── Phase 3: SUMMARY ─────────────────────────────────────────────
    print()
    print("=" * 60)
    ver = bump_version(wb)
    save_workbook(wb)
    print(f"  DONE! Translated: {total_translated}, Failed: {total_failed}")
    print(f"  Version: {ver}")
    print("=" * 60)




# ── validate ─────────────────────────────────────────────────────────

def cmd_validate() -> None:
    """Validate all translations in the dictionary using advanced Validator."""
    from src.core.validator import Validator
    langs = load_languages()
    wb = open_or_create_workbook()
    ws = wb[SHEET_NAME]

    header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    col_map = {h: i + 1 for i, h in enumerate(header) if h}

    # Pass BLOCK_JSON to validator for regex-aware checks
    validator = Validator(str(BLOCK_JSON) if BLOCK_JSON.exists() else None)

    # Build shadok exclusion set by orig only (never by new). Integrity uses strict resolve.
    shadok_row_set: set[int] = set()
    shadok_config = load_shadok_config()
    shadok_resolve_error: str | None = None
    shadok_resolved: list[tuple[int, str, str]] = []
    if shadok_config:
        mapping_for_exclude = shadok_config.get("mapping", [])
        shadok_row_set = build_shadok_exclusion_rows(ws, col_map, mapping_for_exclude)
        try:
            shadok_resolved = resolve_shadok_mapping_rows(ws, col_map, mapping_for_exclude)
        except ValueError as e:
            shadok_resolve_error = str(e)
        if shadok_row_set:
            print(f"  Excluding {len(shadok_row_set)} shadok rows from structural validation.")

    errors = 0
    checked = 0

    print(f"Starting validation for {len([l for l in langs if l != 'ru'])} languages...")

    for row in range(2, ws.max_row + 1):
        if row in shadok_row_set:
            continue  # skip shadok rows
        original = ws.cell(row, col_map["Original"]).value
        if not original:
            continue
        original_str = str(original)
        
        for lc in langs:
            if lc not in col_map or lc == "ru":
                continue
            translation = ws.cell(row, col_map[lc]).value
            if not translation:
                continue
            
            checked += 1
            row_errors = validator.validate_row(original_str, str(translation), lc)
            if row_errors:
                errors += len(row_errors)
                print(f"  [Row {row}][{lc}] Error(s):")
                for err in row_errors:
                    print(f"    - {err}")

    print(f"\n--- Translation checks: {checked} checked, {errors} issues ---")

    # Phase 2: Exact block validation (blocks.json vs Original column)
    if validator.blocks:
        print("\nRunning exact block validation (blocks.json)...")
        originals = {}
        for row in range(2, ws.max_row + 1):
            val = ws.cell(row, col_map["Original"]).value
            if val:
                originals[row] = str(val)

        block_errors = validator.validate_blocks(originals)
        if block_errors:
            errors += len(block_errors)
            for err in block_errors:
                print(f"  {err}")
            print(f"--- Block regex checks: {len(block_errors)} issues ---")
        else:
            print("--- Block regex checks: all OK ---")

    # Phase 3: Shadok integrity (resolve + non-empty + max_line_length)
    if shadok_config:
        print("\nRunning Shadok integrity checks...")
        shadok_errors = 0
        mapping = shadok_config.get("mapping", [])
        max_line_len = int(shadok_config.get("max_line_length", 39))
        max_lines = int(shadok_config.get("max_lines", 35))
        target_langs = get_shadok_target_langs()

        if shadok_resolve_error:
            shadok_errors += 1
            print(f"  [SHADOK] Resolution failed: {shadok_resolve_error}")
        else:
            if len(shadok_resolved) != len(mapping):
                shadok_errors += 1
                print(
                    f"  [SHADOK] Expected {len(mapping)} mapped rows, resolved {len(shadok_resolved)}"
                )
            for lc in target_langs:
                if lc not in col_map:
                    continue
                texts = [
                    "" if ws.cell(row_idx, col_map[lc]).value is None
                    else str(ws.cell(row_idx, col_map[lc]).value)
                    for row_idx, _o, _n in shadok_resolved
                ]
                # Trailing blank/space pads are OK (shorter reflow still fits the screen)
                content_slots = list(texts)
                while content_slots and not content_slots[-1].strip():
                    content_slots.pop()
                if not content_slots:
                    shadok_errors += 1
                    print(f"  [SHADOK][{lc}] empty block")
                    continue
                # Expand last-slot [[LF]] packs into visual lines for height/width checks
                visual_lines: list[str] = []
                for slot_i, text in enumerate(content_slots):
                    row_idx = shadok_resolved[slot_i][0]
                    parts = expand_shadok_visual_lines(text)
                    if not parts:
                        if text is None or str(text) == "":
                            shadok_errors += 1
                            print(f"  [SHADOK][Row {row_idx}][{lc}] missing cell")
                        continue
                    visual_lines.extend(parts)
                    for part in parts:
                        if not part.strip():
                            continue  # intentional blank visual row
                        vl = visual_length(part)
                        if vl > max_line_len:
                            shadok_errors += 1
                            print(
                                f"  [SHADOK][Row {row_idx}][{lc}] visual_length "
                                f"{vl} > {max_line_len}"
                            )
                if len(visual_lines) > max_lines:
                    shadok_errors += 1
                    print(
                        f"  [SHADOK][{lc}] {len(visual_lines)} visual lines exceed "
                        f"screen height budget {max_lines}"
                    )

        errors += shadok_errors
        print(f"--- Shadok integrity: {shadok_errors} issues ---")

    print(f"\nValidation complete. Total issues: {errors}")


# ── export ───────────────────────────────────────────────────────────

def export_language(
    lc: str,
    wb: openpyxl.Workbook | None = None,
    ws: openpyxl.worksheet.worksheet.Worksheet | None = None,
    col_map: dict[str, int] | None = None,
    shadok_rows: set[int] | None = None,
) -> tuple[Path, int, int]:
    """Export a single language to CSV file (original, translation).
    
    Returns (csv_path, entry_count, missing_count).
    """
    if wb is None or ws is None or col_map is None:
        wb = open_or_create_workbook()
        ws = wb[SHEET_NAME]
        header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
        col_map = {h: i + 1 for i, h in enumerate(header) if h}

    if lc not in col_map:
        raise ExportError(f"Language column '{lc}' not found in dictionary!")

    if shadok_rows is None:
        shadok_config = load_shadok_config()
        if shadok_config:
            shadok_rows = build_shadok_exclusion_rows(
                ws, col_map, shadok_config.get("mapping", [])
            )
        else:
            shadok_rows = set()

    TRANSLATIONS_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = TRANSLATIONS_DIR / f"{lc}.csv"

    count = 0
    missing_count = 0
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["original", "translation"])
        for row in range(2, ws.max_row + 1):
            original = ws.cell(row, col_map["Original"]).value
            if not original:
                continue

            translation = ws.cell(row, col_map[lc]).value

            # Shadok blanks must stay blank — never fall back to EN/RU originals
            if row in shadok_rows:
                if translation is None or str(translation) == "":
                    translation = SHADOK_BLANK_CELL
                elif not str(translation).strip():
                    translation = SHADOK_BLANK_CELL
            elif not translation or not str(translation).strip():
                english_fallback = ws.cell(row, col_map["en"]).value if "en" in col_map else None
                translation = english_fallback if english_fallback and str(english_fallback).strip() else original
                missing_count += 1

            writer.writerow([detokenize(str(original)), detokenize(str(translation))])
            count += 1

    return csv_path, count, missing_count


def cmd_export() -> None:
    """Export per-language CSV files (original, translation) for the bin builder."""
    langs = load_languages()
    wb = open_or_create_workbook()
    ws = wb[SHEET_NAME]

    header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    col_map = {h: i + 1 for i, h in enumerate(header) if h}

    shadok_rows: set[int] = set()
    shadok_config = load_shadok_config()
    if shadok_config:
        shadok_rows = build_shadok_exclusion_rows(
            ws, col_map, shadok_config.get("mapping", [])
        )

    TRANSLATIONS_DIR.mkdir(parents=True, exist_ok=True)
    missing_total = 0

    for lc in langs:
        if lc not in col_map or lc == "ru":
            continue
        csv_path, count, missing_count = export_language(lc, wb, ws, col_map, shadok_rows)
        missing_total += missing_count
        print(f"  {lc}.csv: {count} entries" + (f" ({missing_count} missing translations filled with fallback)" if missing_count else ""))

    if missing_total > 0:
        print(f"\n[ALERT] Export finished with {missing_total} missing translations!")
        print("Run `python -m src.main translate` to translate missing lines.")
    else:
        print("\nExport done.")

    print("\n[BUILD] Auto-building binaries...")
    cmd_build()


def get_translation_size_threshold(search_dirs: list[Path] | None = None) -> int:
    """Compute the minimum acceptable size for a translation.bin file.

    Finds the minimum size among valid translation binaries (>= 100 KB)
    and divides it by 2. Returns DEFAULT_MIN_TRANSLATION_SIZE if no valid binaries exist.
    """
    if search_dirs is None:
        search_dirs = [OUTPUT_DIR, DIST_DIR]

    valid_sizes: list[int] = []
    for d in search_dirs:
        if not d.exists():
            continue
        for bin_file in d.glob("**/*translation*.bin"):
            try:
                sz = bin_file.stat().st_size
                if sz >= MIN_CORRUPT_THRESHOLD:
                    valid_sizes.append(sz)
            except OSError:
                pass

    if valid_sizes:
        min_valid = min(valid_sizes)
        return min_valid // 2
    return DEFAULT_MIN_TRANSLATION_SIZE


def regenerate_translation_bin(lc: str) -> Path:
    """Regenerate CSV from dictionary and compile translation.bin for a language."""
    print(f"  [REGEN] Re-exporting CSV and recompiling translation_{lc}.bin...")
    csv_path, count, _ = export_language(lc)
    bin_path = OUTPUT_DIR / f"translation_{lc}.bin"
    result = subprocess.run(bin_build_cmd(lc, csv_path, bin_path), capture_output=True, text=True)
    if result.returncode != 0:
        raise ExportError(f"Failed to build binary for {lc}: {result.stderr}")
    return bin_path


def verify_and_regenerate_translation(
    lc: str,
    bin_path: Path,
    min_threshold: int | None = None,
) -> tuple[Path, int]:
    """Verify binary exists and meets minimum size threshold; regenerate if undersized.

    Returns (bin_path, file_size_in_bytes).
    Raises ExportError if binary remains below min_threshold after regeneration.
    """
    if min_threshold is None:
        min_threshold = get_translation_size_threshold()

    if not bin_path.exists():
        print(f"  [REGEN] {bin_path.name} not found. Triggering generation...")
        bin_path = regenerate_translation_bin(lc)

    current_size = bin_path.stat().st_size
    if current_size < min_threshold:
        size_kb = round(current_size / 1024, 2)
        thresh_kb = round(min_threshold / 1024, 2)
        print(
            f"  [WARN] {bin_path.name} is undersized: {current_size} bytes ({size_kb} KB) "
            f"< threshold {min_threshold} bytes ({thresh_kb} KB). Automatically regenerating..."
        )
        bin_path = regenerate_translation_bin(lc)
        current_size = bin_path.stat().st_size
        new_kb = round(current_size / 1024, 2)
        if current_size < min_threshold:
            raise ExportError(
                f"Binary {bin_path.name} ({current_size} bytes / {new_kb} KB) remains below "
                f"minimum threshold {min_threshold} bytes ({thresh_kb} KB) after regeneration! "
                f"Check dictionary translations for '{lc}'."
            )
        print(f"  [REGEN OK] {bin_path.name} successfully regenerated: {current_size} bytes ({new_kb} KB).")

    return bin_path, current_size


def verify_remote_release_assets(dbi_ver: str, local_assets: list[Path], min_threshold: int) -> None:
    """Verify uploaded release assets on GitHub, checking file sizes in KB."""
    print(f"\n  [VERIFY] Checking uploaded assets on GitHub Release {dbi_ver}...")
    res = subprocess.run(
        ["gh", "release", "view", dbi_ver, "--json", "assets"],
        capture_output=True, text=True, encoding="utf-8"
    )
    if res.returncode != 0:
        raise ExportError(f"Failed to query GitHub release assets: {res.stderr}")

    try:
        data = json.loads(res.stdout)
        remote_assets = {a["name"]: a["size"] for a in data.get("assets", [])}
    except Exception as e:
        raise ExportError(f"Failed to parse GitHub release assets JSON: {e}")

    failed = 0
    for local_p in local_assets:
        fname = local_p.name
        local_size = local_p.stat().st_size
        local_kb = round(local_size / 1024, 2)

        if fname not in remote_assets:
            print(f"  [ERROR] Asset '{fname}' was not found in GitHub Release!")
            failed += 1
            continue

        remote_size = remote_assets[fname]
        remote_kb = round(remote_size / 1024, 2)

        if "translation" in fname and remote_size < min_threshold:
            print(
                f"  [ERROR] {fname}: Uploaded size {remote_size} bytes ({remote_kb} KB) "
                f"is below threshold {min_threshold} bytes!"
            )
            failed += 1
        elif remote_size != local_size:
            print(
                f"  [ERROR] {fname}: Size mismatch! Local has {local_size} bytes ({local_kb} KB), "
                f"GitHub has {remote_size} bytes ({remote_kb} KB)!"
            )
            failed += 1
        else:
            print(f"  [UPLOAD OK] {fname}: {remote_size} bytes ({remote_kb} KB) confirmed on GitHub.")

    if failed > 0:
        raise ExportError(f"GitHub Release asset verification failed ({failed} defective or missing files)!")
    print(f"  [VERIFY OK] All {len(local_assets)} release assets successfully verified on GitHub.\n")



def cmd_sync() -> None:
    """Sync Excel dictionary with translations/ua.csv and ru.csv."""
    langs = load_languages()
    wb = open_or_create_workbook()
    ws = wb[SHEET_NAME]

    # Ensure header row
    expected_cols = ["Original"] + list(langs.keys())
    if ws.max_row == 0 or ws.cell(1, 1).value is None:
        for ci, col in enumerate(expected_cols, 1):
            ws.cell(1, ci, col)

    header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]

    # Add missing language columns
    for lang_code in langs:
        if lang_code not in header:
            idx = len(header) + 1
            ws.cell(1, idx, lang_code)
            header.append(lang_code)

    col_map = {h: i + 1 for i, h in enumerate(header) if h}

    # 1. Collect all current keys from Excel
    excel_keys = {}  # original_text -> list of row_indices
    for row in range(2, ws.max_row + 1):
        val = ws.cell(row, col_map["Original"]).value
        if val:
            v_str = str(val)
            if v_str not in excel_keys:
                excel_keys[v_str] = []
            excel_keys[v_str].append(row)

    # 2. Collect all valid keys from source CSVs
    source_data = {} # key -> tokenized_text

    # Read from DATA_DIR (Source of truth), NOT translations/
    for csv_file in [DATA_DIR / "ua.csv", DATA_DIR / "ru.csv"]:
        path = Path(csv_file)
        if not path.exists(): continue

        with open(path, "r", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            for row in reader:
                if len(row) >= 1:
                    orig_tok = tokenize(row[0])
                    if not orig_tok: continue
                    if orig_tok not in source_data:
                        trans = tokenize(row[1]) if len(row) > 1 else orig_tok
                        source_data[orig_tok] = trans

    # 3. Synchronize: Add missing, update existing
    # NOTE: We do NOT delete rows that are not in source CSVs anymore
    # This preserves manually added rows in the dictionary
    added = 0

    for orig_tok, trans_tok in source_data.items():
        if orig_tok not in excel_keys:
            # Add new row
            new_row = ws.max_row + 1
            ws.cell(new_row, col_map["Original"], orig_tok)
            if "ru" in col_map: ws.cell(new_row, col_map["ru"], trans_tok)
            if "ua" in col_map: ws.cell(new_row, col_map["ua"], trans_tok)
            added += 1
            excel_keys[orig_tok] = [new_row]

    # 4. Remove duplicates only (keep first occurrence)
    duplicates_removed = 0
    all_duplicate_rows: list[int] = []
    for orig, row_indices in excel_keys.items():
        if len(row_indices) > 1:
            print(f"  [SYNC] Merging and removing {len(row_indices)-1} duplicate(s) for: {repr(orig[:30])}...")
            first_row = row_indices[0]
            for dup_row in row_indices[1:]:
                for col in range(1, ws.max_column + 1):
                    first_val = ws.cell(first_row, col).value
                    dup_val = ws.cell(dup_row, col).value
                    first_empty = first_val is None or not str(first_val).strip()
                    dup_has_val = dup_val is not None and str(dup_val).strip() != ""
                    if first_empty and dup_has_val:
                        ws.cell(first_row, col, dup_val)
                all_duplicate_rows.append(dup_row)

    for row_idx in sorted(all_duplicate_rows, reverse=True):
        ws.delete_rows(row_idx)
        duplicates_removed += 1

    # Bump version or just update status
    ver = get_version(wb)
    print(f"Sync done. Added: {added}, Duplicates removed: {duplicates_removed}, Version: {ver}")
    save_workbook(wb)


# ── build ────────────────────────────────────────────────────────────

def cmd_build() -> None:
    """Run build_translation_bin.py for each exported CSV and verify binary sizes."""
    langs = load_languages()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    min_threshold = get_translation_size_threshold()
    print(f"  [BUILD] Size threshold for valid binaries: {min_threshold} bytes ({round(min_threshold / 1024, 2)} KB)")

    for lc in langs:
        if lc == "ru":
            continue
        csv_path = TRANSLATIONS_DIR / f"{lc}.csv"
        if not csv_path.exists():
            print(f"  Skip {lc}: no CSV")
            continue
        bin_path = OUTPUT_DIR / f"translation_{lc}.bin"
        print(f"  Building {bin_path.name}...")
        result = subprocess.run(bin_build_cmd(lc, csv_path, bin_path), capture_output=True, text=True)
        if result.returncode != 0:
            print(f"  [!] Error building {lc}: {result.stderr}")
            continue

        bin_path, sz = verify_and_regenerate_translation(lc, bin_path, min_threshold)
        print(f"  OK: {bin_path.name} ({round(sz / 1024, 2)} KB)")

    print("Build done.")


def cmd_dist() -> None:
    """Organize NRO and translation bins into per-language folders in 'dist'."""
    langs = load_languages()

    if DIST_DIR.exists():
        for attempt in range(5):
            try:
                shutil.rmtree(DIST_DIR)
                break
            except PermissionError:
                if attempt < 4:
                    print(f"  [!] dist/ is locked. Retrying in 2s... ({attempt + 1}/5)")
                    time.sleep(2)
                else:
                    print("  [CRITICAL] Could not clean dist/ — close Explorer or other programs using it.")
                    raise
    DIST_DIR.mkdir(parents=True)

    # Find the latest patched DBI NRO file
    source_nro = get_patched_nro_path()
    if not source_nro:
        print("  [ERROR] No DBI.*_patched.nro file found in root!")
        return

    nro_ver = get_nro_version()
    print(f"  Using patched NRO: {source_nro.name} (version {nro_ver})")
    min_threshold = get_translation_size_threshold()
    print(f"  [DIST] Minimum translation size threshold: {min_threshold} bytes ({round(min_threshold / 1024, 2)} KB)")

    for lc in langs:
        if lc == "ru": continue

        bin_path = OUTPUT_DIR / f"translation_{lc}.bin"
        # Verify and regenerate if missing or undersized before copying
        bin_path, _ = verify_and_regenerate_translation(lc, bin_path, min_threshold)

        lang_dist = DIST_DIR / lc
        lang_dist.mkdir(parents=True, exist_ok=True)

        # Copy and rename NRO to DBI.nro as requested by user's example
        shutil.copy2(source_nro, lang_dist / "DBI.nro")
        # Copy and rename BIN to translation.bin
        target_bin = lang_dist / "translation.bin"
        shutil.copy2(bin_path, target_bin)
        dist_sz = target_bin.stat().st_size
        if dist_sz < min_threshold:
            raise ExportError(
                f"Dist file {target_bin} is undersized: {dist_sz} bytes < threshold {min_threshold} bytes!"
            )

        print(f"  [OK] {lc}: DBI.nro + translation.bin ({round(dist_sz / 1024, 2)} KB)")

    print(f"\nOrganization in 'dist' folder complete using {source_nro.name}")


# Block lines DBI never runs through the translator (the screen shows the Russian original).
ALIGN_ANCHORS = {
    "TITLE_INFO_HEADER": ("TitleId : {} BID: {}", "Meta SDK: {},  Program SDK: {}"),
}


def cmd_align() -> None:
    """Align colons in blocks by longest line per language per block."""

    blocks = load_blocks()
    if not blocks:
        print("No blocks defined in blocks.json.")
        return

    langs = load_languages()
    wb = open_or_create_workbook()
    ws = wb[SHEET_NAME]
    header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    col_map = {h: i + 1 for i, h in enumerate(header) if h}

    # Explicitly exclude Shadok rows from alignment mutations
    shadok_row_set: set[int] = set()
    shadok_config = load_shadok_config()
    if shadok_config:
        shadok_row_set = build_shadok_exclusion_rows(
            ws, col_map, shadok_config.get("mapping", [])
        )
        if shadok_row_set:
            print(f"  Excluding {len(shadok_row_set)} shadok rows from align.")

    # Cache all Original values for faster matching
    originals = {}  # row -> original_str
    for row in range(2, ws.max_row + 1):
        val = ws.cell(row, col_map["Original"]).value
        if val:
            originals[row] = str(val)

    # Build grouped_data[block_id] = list of matched row indices
    grouped_data = {}  # block_id -> [row_idx, ...]

    for bid, patterns in blocks.items():
        matched_rows = []
        for pattern in patterns:
            found = False
            skipped_shadok = False
            for row, orig_val in originals.items():
                if orig_val == pattern:
                    if row in shadok_row_set:
                        skipped_shadok = True
                        continue
                    matched_rows.append(row)
                    found = True
                    break

            if not found and not skipped_shadok:
                print(f"  [WARN] String not found for block {bid}: {pattern[:50]}...")

        matched_rows = [r for r in matched_rows if r not in shadok_row_set]
        if matched_rows:
            grouped_data[bid] = matched_rows

    if not grouped_data:
        print("No rows found matching blocks.json patterns.")
        return

    lang_cols = {lc: col_map[lc] for lc in langs if lc in col_map and lc != "ru"}

    affected_count = 0

    # Process each block
    for bid, matched_rows in grouped_data.items():
        print(f"  Aligning block: {bid:<25} (Rows: {len(matched_rows)})")

        # Special handling for NSP_INSTALL_ANSWERS: pad to exactly 4 chars
        if bid == "NSP_INSTALL_ANSWERS":
            for lc, col_idx in lang_cols.items():
                for row_idx in matched_rows:
                    val = ws.cell(row_idx, col_idx).value
                    if not val:
                        continue
                    val_str = str(val)
                    stripped = val_str.strip()
                    char_count = len(stripped)

                    if char_count >= 4:
                        new_val = stripped[:4]
                    elif char_count == 3:
                        new_val = stripped + " "
                    elif char_count == 2:
                        new_val = " " + stripped + " "
                    elif char_count == 1:
                        new_val = " " + stripped + "  "
                    else:
                        new_val = "    "

                    if new_val != val_str:
                        ws.cell(row_idx, col_idx, new_val)
                        affected_count += 1
            continue

        # Special handling for TITLE_INFO block with double-colon strings
        is_title_info = (bid == "TITLE_INFO")

        # Lines DBI never translates keep the Russian colon column: the block aligns to it.
        anchor_rows = [r for r in matched_rows if originals[r] in ALIGN_ANCHORS.get(bid, ())]
        if anchor_rows:
            anchor_col = originals[anchor_rows[0]].index(":")
            for lc, col_idx in lang_cols.items():
                for row_idx in matched_rows:
                    val = ws.cell(row_idx, col_idx).value
                    orig = originals[row_idx]
                    if row_idx in anchor_rows:
                        new_val = orig
                    elif not val or ":" not in str(val):
                        continue
                    else:
                        prefix, suffix = str(val).strip().split(":", 1)
                        label = prefix.rstrip()
                        if len(label) > anchor_col:
                            print(f"  [WARN] {bid} [{lc}] label longer than {anchor_col}: {label!r}")
                        # a label that fills the column gets the colon right after it ("LFS мод.:");
                        # the space after the colon comes from the original ("Имя     : ")
                        new_val = (label + " " * max(anchor_col - len(label), 0) + ":" + suffix).rstrip()
                        new_val += orig[len(orig.rstrip()):]
                    if new_val != val:
                        ws.cell(row_idx, col_idx, new_val)
                        affected_count += 1
            continue

        # For each language, find max length and align
        for lc, col_idx in lang_cols.items():
            # Find max prefix length for this language in this block
            max_len = 0
            for row_idx in matched_rows:
                val = ws.cell(row_idx, col_idx).value
                if not val:
                    continue
                val_str = str(val).strip()

                if ":" in val_str:
                    # For TITLE_INFO: only consider first colon for alignment
                    if is_title_info:
                        prefix = val_str.split(":", 1)[0]
                    else:
                        prefix = val_str.split(":", 1)[0]
                    clean_prefix = prefix.rstrip()
                    max_len = max(max_len, len(clean_prefix))

            if max_len == 0:
                continue

            # Align all rows in this block for this language
            target_len = max_len + 1  # +1 for at least one space before colon

            for row_idx in matched_rows:
                val = ws.cell(row_idx, col_idx).value
                if not val:
                    continue
                val_str = str(val).strip()

                if ":" in val_str:
                    prefix, suffix = val_str.split(":", 1)
                    clean_prefix = prefix.rstrip()
                    current_len = len(clean_prefix)

                    padding = target_len - current_len
                    if padding < 1:
                        padding = 1

                    new_val = clean_prefix + (' ' * padding) + ':' + suffix

                    if new_val != val_str:
                        ws.cell(row_idx, col_idx, new_val)
                        affected_count += 1

    if affected_count > 0:
        ver = bump_version(wb)
        save_workbook(wb)
        print(f"\nAlignment done. Adjusted {affected_count} cells. Version: {ver}")
    else:
        print("\nAlignment done. No changes needed.")




# ── shadok ───────────────────────────────────────────────────────────

SHADOK_MAX_ATTEMPTS = 3  # attempt 0..2; each retry uses a stricter prompt


def repad_shadok_language_slots(
    ws,
    col_map: dict,
    resolved: list[tuple[int, str, str]],
    lang_code: str,
) -> int:
    """Blank out trailing Shadok slots that are empty or still equal to Russian orig.

    Returns how many cells were changed to SHADOK_BLANK_CELL.
    """
    if lang_code not in col_map:
        return 0
    col = col_map[lang_code]
    values: list[str | None] = []
    for row_idx, orig, _new in resolved:
        raw = ws.cell(row_idx, col).value
        values.append(None if raw is None else str(raw))

    last_content = -1
    for i, (val, (_row, orig, _new)) in enumerate(zip(values, resolved)):
        if val is None:
            continue
        if not str(val).strip():
            continue
        if str(val).strip() == str(orig).strip():
            continue  # still Russian — treat as non-content for trailing cut
        last_content = i

    changed = 0
    for i, (row_idx, orig, _new) in enumerate(resolved):
        if i <= last_content:
            continue
        cur = values[i]
        if cur == SHADOK_BLANK_CELL:
            continue
        ws.cell(row_idx, col, SHADOK_BLANK_CELL)
        changed += 1
    return changed


def is_shadok_block_complete(
    ws,
    col_idx: int,
    resolved: list[tuple[int, str, str]],
) -> bool:
    """Check whether the entire Shadok block for a language column is complete.

    A block is considered complete if:
    1. Every slot is populated (not None and not empty string "").
       SHADOK_BLANK_CELL (" ") is a valid populated slot for spacer/tail rows.
    2. No slot leaks the Russian original (val.strip() != orig.strip()).
    3. The block contains real multi-line translation content (at least 5 unique
       non-blank lines), guarding against dummy placeholders.
    """
    unique_content: set[str] = set()
    for row_idx, orig, _new in resolved:
        val = ws.cell(row_idx, col_idx).value
        if val is None or str(val) == "":
            return False
        val_str = str(val).strip()
        if val_str and val_str == str(orig).strip():
            return False
        if val_str:
            unique_content.add(val_str)
    return len(unique_content) >= 5


def cmd_shadok() -> None:
    """Localize Shadok parody texts (mapping.new) into rows identified by mapping.orig.

    Per language: up to SHADOK_MAX_ATTEMPTS AI calls with escalating prompt strictness.
    Malformed attempts never write cells for that language.

    Skips languages that are already complete unless -f / --force is given.
    ``--pad-only``: do not call AI; only blank trailing slots that still leak Russian.
    """
    config = load_shadok_config()
    if not config:
        print("  [ERROR] data/shadok.json not found.")
        return

    mapping = config.get("mapping", [])
    if not mapping:
        print("  [ERROR] shadok.json mapping is empty.")
        return

    max_line_length = int(config.get("max_line_length", 39))
    max_lines = int(config.get("max_lines", 35))
    target_langs = get_shadok_target_langs()
    pad_only = "--pad-only" in sys.argv
    force = "-f" in sys.argv or "--force" in sys.argv or os.environ.get("DBI_SHADOK_FORCE") == "1"
    langs_filter = os.environ.get("DBI_SHADOK_LANGS", "").strip()
    if langs_filter:
        wanted = {x.strip() for x in langs_filter.split(",") if x.strip()}
        target_langs = [lc for lc in target_langs if lc in wanted]
        if not target_langs:
            print(f"  [ERROR] --langs matched nothing from {sorted(wanted)}")
            return

    wb = open_or_create_workbook()
    ws = wb[SHEET_NAME]
    header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    col_map = {h: i + 1 for i, h in enumerate(header) if h}

    try:
        resolved = resolve_shadok_mapping_rows(ws, col_map, mapping)
    except ValueError as e:
        print(f"  [ERROR] {e}")
        print("  No cells written.")
        return

    if pad_only:
        print()
        print("=" * 60)
        print("  DBI SHADOK PAD-ONLY (no AI)")
        print("=" * 60)
        total = 0
        for lc in target_langs:
            if lc not in col_map:
                continue
            n = repad_shadok_language_slots(ws, col_map, resolved, lc)
            if n:
                print(f"  [PAD][{lc}] blanked {n} trailing slots")
            total += n
        if total:
            save_workbook(wb)
        print(f"  DONE! Blanked {total} cells total. Re-run export/build/dist.")
        return

    source = "\n".join(new for _, _, new in resolved)
    slot_count = len(resolved)
    shadok_model = getattr(ai_client, "MODEL_WEB2API_SHADOK", ai_client.MODEL)

    print()
    print("=" * 60)
    print("  DBI SHADOK LOCALIZER")
    print("=" * 60)
    print(f"  Provider  : {ai_client.PROVIDER} (model: {shadok_model})")
    print(f"  Screen    : <= {max_lines} lines tall, <= {max_line_length} chars wide")
    print(
        f"  Dict slots: {slot_count} "
        f"(pad if fewer; pack {slot_count + 1}..{max_lines} into last slot via [[LF]])"
    )
    print(f"  Attempts  : {SHADOK_MAX_ATTEMPTS} (stricter prompt each retry)")
    print(f"  Languages : {len(target_langs)} ({', '.join(target_langs)})")
    if force:
        print("  Mode      : FORCE (--force / -f active)")
    print("-" * 60)

    pending_langs = []
    for lc in target_langs:
        if lc not in col_map:
            print(f"  [SKIP][{lc}] no workbook column")
            continue
        if not force and is_shadok_block_complete(ws, col_map[lc], resolved):
            print(f"  [SKIP][{lc}] Shadok block already complete. Use -f / --force to re-translate.")
            continue
        pending_langs.append(lc)

    if not pending_langs:
        print("-" * 60)
        print("  All requested Shadok blocks are already complete! Nothing to translate.")
        print("  Use -f / --force to force re-translation.")
        print("=" * 60)
        return

    init_session_shadok()

    ok_langs = 0
    fail_langs = 0

    for lc in pending_langs:
        if lc not in col_map:
            print(f"  [SKIP][{lc}] no workbook column")
            continue

        print(f"  [SHADOK] -> {lc} ...")
        prev_error: str | None = None
        prev_text: str | None = None
        lines: list[str] | None = None

        for attempt in range(SHADOK_MAX_ATTEMPTS):
            level = f"attempt {attempt + 1}/{SHADOK_MAX_ATTEMPTS}"
            if attempt > 0:
                print(f"  [SHADOK][{lc}] retry with stricter prompt ({level})")
            try:
                result = translate_shadok_block(
                    source,
                    [lc],
                    max_line_length,
                    expected_lines=max_lines,
                    attempt=attempt,
                    previous_error=prev_error,
                    previous_text=prev_text,
                )
                if lc not in result:
                    raise ValueError(f"Missing language key {lc!r} in AI response")
                prev_text = result[lc]
                lines = parse_and_validate_shadok_block(
                    result[lc], max_lines, max_line_length
                )
                fitted = fit_shadok_lines_to_slots(lines, slot_count, max_line_length)
                lines = fitted  # store fitted for write path below
                break
            except Exception as e:
                prev_error = str(e)
                print(f"  [ERROR][{lc}] ({level}) {e}")
                lines = None

        if lines is None:
            print(f"  [ERROR][{lc}] Writing zero cells for this language.")
            fail_langs += 1
            continue

        for (row_idx, _orig, _new), line in zip(resolved, lines):
            ws.cell(row_idx, col_map[lc], line)
        save_workbook(wb)
        ok_langs += 1
        visual_n = sum(len(expand_shadok_visual_lines(line)) for line in lines if str(line).strip())
        print(f"  [OK][{lc}] Wrote {slot_count} slots ({visual_n} visual lines on screen)")

    print()
    print("=" * 60)
    print(f"  DONE! OK: {ok_langs}, Failed: {fail_langs}")
    print("  Original column unchanged. No version bump.")
    print("=" * 60)


# ── clear ────────────────────────────────────────────────────────────

def cmd_clear(lang_code: str) -> None:
    """Clear all translations for a specific language in the dictionary."""
    if not DICT_PATH.exists():
        print("No dictionary found.")
        return

    wb = openpyxl.load_workbook(DICT_PATH)
    if SHEET_NAME not in wb.sheetnames:
        print(f"Sheet {SHEET_NAME} not found.")
        return

    ws = wb[SHEET_NAME]
    header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    col_map = {h: i + 1 for i, h in enumerate(header) if h}

    if lang_code not in col_map:
        print(f"Language '{lang_code}' not found in dictionary columns.")
        return

    col_idx = col_map[lang_code]
    cleared = 0
    for row in range(2, ws.max_row + 1):
        if ws.cell(row, col_idx).value:
            ws.cell(row, col_idx).value = None
            cleared += 1

    ver = bump_version(wb)
    save_workbook(wb)
    print(f"Cleared {cleared} entries for '{lang_code}'. Version: {ver}")


# ── main ─────────────────────────────────────────────────────────────

def cmd_deploy() -> None:
    """Commit, push and create a GitHub release with assets."""

    # 1. Get versions & Check completeness
    try:
        patched_nro = get_patched_nro_path()
        if not patched_nro:
            print("  [ERROR] No DBI.*_patched.nro file found!")
            return

        dbi_ver = get_nro_version()
        print(f"  Using patched NRO: {patched_nro.name} (version {dbi_ver})")

        wb = open_or_create_workbook()
        ws = wb[SHEET_NAME]
        patcher_ver = get_version(wb)

        header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
        col_map = {h: i + 1 for i, h in enumerate(header) if h}
        langs = load_languages()
        lang_codes = [lc for lc in langs if lc in col_map and lc != "ru"]

        print("  [CHECK] Verifying translation completeness...")
        shadok_rows: set[int] = set()
        shadok_config = load_shadok_config()
        if shadok_config:
            shadok_rows = build_shadok_exclusion_rows(
                ws, col_map, shadok_config.get("mapping", [])
            )

        missing_count = 0
        for row in range(2, ws.max_row + 1):
            if not ws.cell(row, col_map["Original"]).value:
                continue
            for lc in lang_codes:
                val = ws.cell(row, col_map[lc]).value
                # Intentional Shadok blank pads (" ") are complete, not missing.
                if row in shadok_rows:
                    if val is None or str(val) == "":
                        missing_count += 1
                    continue
                if not val or not str(val).strip():
                    missing_count += 1

        if missing_count > 0:
            print(f"  [ERROR] Cannot deploy: Found {missing_count} missing translations!")
            print("  Please run 'python -m src.main translate' first.")
            return

    except Exception as e:
        print(f"  [ERROR] Preparation failed: {e}")
        return

    # 2. Copy files to target directories (always execute)
    print("  [COPY] Copying files to target directories...")
    try:
        # Find the patched NRO
        patched_nro = get_patched_nro_path()

        if not patched_nro:
            print(f"  [WARN] No patched NRO found for version {dbi_ver}")
        else:
            print(f"  [COPY] Using: {patched_nro.name}")
            # Copy to D:\git\dev\_kefir\kefir\switch\DBI\DBI.nro
            kefir_dir = Path("D:/git/dev/_kefir/kefir/switch/DBI")
            kefir_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(patched_nro, kefir_dir / "DBI.nro")
            print(f"  [COPY] {patched_nro.name} -> {kefir_dir / 'DBI.nro'}")

            # Copy translation_en.bin to D:\git\dev\_kefir\kefir\switch\DBI\translation.bin
            en_bin = OUTPUT_DIR / "translation_en.bin"
            min_threshold = get_translation_size_threshold()
            if en_bin.exists():
                en_bin, en_sz = verify_and_regenerate_translation("en", en_bin, min_threshold)
                shutil.copy2(en_bin, kefir_dir / "translation.bin")
                copied_en = kefir_dir / "translation.bin"
                if copied_en.stat().st_size < min_threshold:
                    raise ExportError(f"Copied Kefir translation.bin is undersized: {copied_en.stat().st_size} bytes!")
                print(f"  [COPY] translation_en.bin ({round(en_sz / 1024, 2)} KB) -> {copied_en}")
            else:
                print(f"  [WARN] translation_en.bin not found")

            # Copy translation_ua.bin to E:\Switch\addons\switch\DBI\translation.bin
            ua_bin = OUTPUT_DIR / "translation_ua.bin"
            if ua_bin.exists():
                ua_bin, ua_sz = verify_and_regenerate_translation("ua", ua_bin, min_threshold)
                switch_dir = Path("E:/Switch/addons/switch/DBI")
                switch_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ua_bin, switch_dir / "translation.bin")
                copied_ua = switch_dir / "translation.bin"
                if copied_ua.stat().st_size < min_threshold:
                    raise ExportError(f"Copied Switch translation.bin is undersized: {copied_ua.stat().st_size} bytes!")
                print(f"  [COPY] translation_ua.bin ({round(ua_sz / 1024, 2)} KB) -> {copied_ua}")
            else:
                print(f"  [WARN] translation_ua.bin not found")

        print("  [COPY] File copying completed!")
    except Exception as e:
        print(f"  [ERROR] File copying failed: {e}")

    # 3. Git operations
    print("  [GIT] Staging changes and pushing...")
    try:
        subprocess.run(["git", "add", "."], check=True)
        # Check if there are changes to commit
        status = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, encoding="utf-8").stdout
        if status.strip():
            subprocess.run(["git", "commit", "-m", f"chore: deploy DBI {dbi_ver} localization (v{patcher_ver})"], check=True)
            subprocess.run(["git", "push", "origin", "master"], check=True)
            print("  [GIT] Changes pushed successfully.")
        else:
            print("  [GIT] No changes to commit.")
    except subprocess.CalledProcessError as e:
        print(f"  [ERROR] Git operation failed: {e}")
        return

    # 4. Prepare release body
    # (template remains same)
    langs_list = """*   **AR** — Arabic
*   **BE** — Belarusian
*   **DE** — German
*   **EN** — English (US)
*   **ENGB** — English (UK)
*   **ES** — Spanish (Spain)
*   **ES419** — Spanish (Latin America)
*   **ET** — Estonian
*   **FR** — French
*   **FRCA** — French (Canada)
*   **HU** — Hungarian
*   **ID** — Indonesian
*   **IT** — Italian
*   **JP** — Japanese
*   **KK** — Kazakh
*   **KR** — Korean
*   **LT** — Lithuanian
*   **LV** — Latvian
*   **NL** — Dutch
*   **PL** — Polish
*   **PT** — Portuguese (Portugal)
*   **PTBR** — Portuguese (Brazil)
*   **UA** — Ukrainian
*   **ZHCN** — Chinese (Simplified)
*   **ZHTW** — Chinese (Traditional)
*   **TH** — Thai
*   **TR** — Turkish"""

    release_body = f"""### 🌍 DBI Multilingual Localization (v{patcher_ver})
![DBI.nro downloads](https://img.shields.io/github/downloads/rashevskyv/DBIPatcher/{dbi_ver}/DBI.nro)

This release provides translations for **DBI version {dbi_ver}**.

> [!IMPORTANT]
> Use the `DBI.nro` and the `translation_XX.bin` files **from this release together**. The translation tables now carry a lookup index that older patched `DBI.nro` builds do not read.

### 🩹 What is new in this update
- **Thai (TH)** translation added (thanks to @supakiat2018, issue #38), with a 16x16 Thai font supplied by the same author. `translation_th.bin` carries the font and the patched `DBI.nro` loads it, so vowel and tone marks are drawn over the consonant. Thai works with DBI 921 only.
- **Arabic (AR)** translation added (thanks to @isloome, PR #37).
- **Hungarian (HU)** translation added (thanks to @oldman63, PR #36).
- **Activity log:** a translated column header wider than its column (for example the Hungarian `Munkamenetek`) no longer fails with `basic_string::_M_create`. The header keeps all its letters and is centred over its column (issue #35).
- **Font:** the Hungarian letters `ő Ő ű Ű` are redrawn bold, like the rest of the font.

### 🆕 What changed in DBI 921 (compared with 920)
- **FTP:** a serious bug in the FTP server is fixed (from the DBI author). No other user-visible changes were found in the 921 binary.
- **Translations:** the patch now supports DBI 921; the red `[ERROR]` status (e.g. after "Waiting for interface to come up:" in MTP) is translated; the USB "connect your console to the PC" prompt fits on one line in Ukrainian, Belarusian, German, French, Lithuanian and Turkish; Ukrainian "Запустити HTTP сервер..." matches the FTP item.
- **Activity log:** the column headers (Player / Sessions / Time), the tabs, the month names, the "[All players]" header and the session events (Launch, Minimize, Switching to, Closing game) are translated.
- **Forwarder settings:** the new shortcut settings (4 CPU cores, video capture, screenshots) are translated for all languages (thanks to @sffinx, PR #30).
- **Save data and game menu:** the save data tabs (Installed / Deleted / Backups) and the "Add to SaltyNX exclusions" menu item are translated (thanks to @samfadel, issue #31).

### 🆕 What changed in DBI 920 (compared with 912)
DBI does not publish a changelog. This list comes from the strings and settings of the 920 binary.
- **Forwarder settings** (new `[Forwarder]` section in `dbi.config`): address space (`32 Bit`, `32 Bit No alias`, `36 Bit`, `39 Bit`, `42 Bit`), four CPU cores, video capture and screenshots. DBI now reads and checks the forwarder's `main.npdm` (`META`, `ACI0`, `ACID`).
- **`PatchDistributionBit`** install option ("Patch XCI originated nca"): NCAs taken from a game card image can be patched.
- **Saves:** new "Increase size (in MB)" action; new "Save data information" and "Ticket information" views.
- **NACP viewer:** new fields `Accessible program index flags` and `Album file export`. **NSO viewer:** module name (`.module_name`) and the `.embedded` part of `.rodata`.
- **On-screen keyboard:** `L+⬅` / `L+➡` jump to the start / end of the line.
- **FTP server** replies were reworked; the old confirmation prompt for deleting lost content is gone.

### 🩹 Translation changes in the 920 release (since v0.0.108)
- **DBI 920 support.** The patch and all 24 translation tables work with DBI 920.
- **Game info panel:** "Total play time", "Game start" and "Game end" are translated also for titles without play data, including lines such as `Total play time : - (2)` (the number is put into the translation).
- **New strings translated:** the forwarder "Address space" setting; "Searching for old placeholders on SD / in NAND" in the cleanup log; the red "Title not installed" message.

### ✨ Earlier in the 912 line (still included)
- Translation engine in this repository (`vendor/dbi_translate`, originally [0xroast/dbi-translate](https://github.com/0xroast/dbi-translate)); hash-index lookups, no menu lag ([#28](https://github.com/rashevskyv/DBIPatcher/issues/28)); translated game info panel ([#25](https://github.com/rashevskyv/DBIPatcher/issues/25)); no "Invalid UTF-8" in the `(+)` menu ([#29](https://github.com/rashevskyv/DBIPatcher/issues/29)); whole `(+)` menu items; aligned game info panel; version line shows the language, e.g. `{dbi_ver}-ua`.

### ✨ Cyrillic glyph repair
The bundled `DBI.nro` repairs the embedded glyphs `Є/є`, `І/і`, and `Ї/ї` used by Ukrainian, Belarusian, and Kazakh translations.

### 📦 Supported Languages
{langs_list}

***

### 🛠️ Installation Instruction
1. Download **`DBI.nro`** (Patched/Compatible version) from this release.
2. Download the **`translation_XX.bin`** file for your desired language.
3. **Rename** the translation file to exactly `translation.bin`.
4. Place both `DBI.nro` and `translation.bin` into the `/switch/DBI/` folder on your SD card.

### 📝 Translation Coverage
This community translation set is still evolving. Some strings may remain untranslated and appear in the original DBI language or use an English fallback. Please report missing or incorrect strings in the project issues.

### 🙏 Credits
- [Bohdan Buinich](https://github.com/BohdanBuinich) — creator of the earlier `dbi-i18n` runtime-translation approach, compatible table format, and Cyrillic font-glyph repair approach.
- [0xroast](https://github.com/0xroast) — author of `dbi-translate`, the runtime patcher this project now includes and extends.
- [supakiat2018](https://github.com/supakiat2018) — Thai translation and 16x16 Thai font ([#38](https://github.com/rashevskyv/DBIPatcher/issues/38)).
- [isloome](https://github.com/isloome) — Arabic translation ([#37](https://github.com/rashevskyv/DBIPatcher/pull/37)).
- [oldman63](https://github.com/oldman63) — Hungarian translation ([#36](https://github.com/rashevskyv/DBIPatcher/pull/36)) and the activity log report ([#35](https://github.com/rashevskyv/DBIPatcher/issues/35)).
- [aldokeita](https://github.com/aldokeita) — Indonesian translation ([#24](https://github.com/rashevskyv/DBIPatcher/pull/24)), missing DBI 905 source strings ([#26](https://github.com/rashevskyv/DBIPatcher/pull/26)), and colored status lines / gate research ([#25](https://github.com/rashevskyv/DBIPatcher/issues/25)).

***
*Note: This NRO is a modified version of the original DBI optimized for these translations.*
"""

    body_path = Path("scratch/release_body.md")
    body_path.parent.mkdir(exist_ok=True)
    body_path.write_text(release_body, encoding="utf-8")

    # 5. GitHub Release - Create or update
    print(f"  [GH] Checking if release {dbi_ver} exists...")
    check_tag = subprocess.run(["gh", "release", "view", dbi_ver], capture_output=True, text=True, encoding="utf-8")

    assets = [str(a) for a in Path("output").glob("translation_*.bin")]
    if not assets:
        raise ExportError("No translation binaries found in output/ to deploy!")

    print(f"  [CHECK] Verifying {len(assets)} translation binaries before upload (threshold: {min_threshold} bytes / {round(min_threshold / 1024, 2)} KB)...")
    for a_str in assets:
        a_path = Path(a_str)
        lc = a_path.stem.replace("translation_", "")
        _, sz = verify_and_regenerate_translation(lc, a_path, min_threshold)
        print(f"  [ASSET OK] {a_path.name}: {sz} bytes ({round(sz / 1024, 2)} KB)")

    # Get the patched NRO for release and rename it for the asset upload
    patched_nro = get_patched_nro_path()
    nro_assets = []
    if patched_nro:
        print(f"  [GH] Preparing NRO asset: {patched_nro.name} -> DBI.nro")
        release_nro = Path("scratch/DBI.nro")
        shutil.copy2(patched_nro, release_nro)
        nro_assets = [str(release_nro)]
    else:
        print(f"  [WARN] No patched NRO found to include in release")

    if check_tag.returncode == 0:
        # Release exists - update assets and notes
        print(f"  [GH] Release {dbi_ver} exists, updating assets and notes...")

        # Add update notice to release body
        from datetime import datetime
        from zoneinfo import ZoneInfo
        kyiv_tz = ZoneInfo("Europe/Kyiv")
        kyiv_time = datetime.now(kyiv_tz).strftime("%Y-%m-%d %H:%M")

        update_notice = f"""> [!WARNING]
> 🔄 **Release updated on {kyiv_time} (Kyiv time) (v{patcher_ver}).** Please redownload both `DBI.nro` and `translation_<lang>.bin` for your language.
"""
        # Insert update notice after the badge line
        badge_line = f"![DBI.nro downloads](https://img.shields.io/github/downloads/rashevskyv/DBIPatcher/{dbi_ver}/DBI.nro)"
        release_body = release_body.replace(
            badge_line,
            badge_line + "\n\n" + update_notice
        )
        body_path.write_text(release_body, encoding="utf-8")

        # Update release notes
        try:
            subprocess.run(["gh", "release", "edit", dbi_ver, "--notes-file", str(body_path)], check=True)
            print(f"  [GH] Release notes updated for {dbi_ver}")
        except subprocess.CalledProcessError as e:
            print(f"  [ERROR] Failed to update release notes: {e}")

        # Upload all assets with --clobber to overwrite existing files
        upload_cmd = ["gh", "release", "upload", dbi_ver, "--clobber"]
        upload_cmd.extend(assets)
        upload_cmd.extend(nro_assets)

        try:
            subprocess.run(upload_cmd, check=True)
            print(f"  [GH] Assets updated successfully in release {dbi_ver}!")
        except subprocess.CalledProcessError as e:
            print(f"  [ERROR] Failed to update assets: {e}")
            raise

        local_assets_to_verify = [Path(a) for a in assets] + [Path(a) for a in nro_assets]
        verify_remote_release_assets(dbi_ver, local_assets_to_verify, min_threshold)
    else:
        # Release doesn't exist - create new one
        print(f"  [GH] Creating new release {dbi_ver}...")

        cmd = [
            "gh", "release", "create", dbi_ver,
            "--title", f"DBI {dbi_ver} Localization",
            "--notes-file", str(body_path)
        ]
        cmd.extend(assets)
        cmd.extend(nro_assets)

        try:
            subprocess.run(cmd, check=True)
            print(f"  [GH] Release {dbi_ver} created successfully!")
        except subprocess.CalledProcessError as e:
            print(f"  [ERROR] GitHub release failed: {e}")
            raise

        local_assets_to_verify = [Path(a) for a in assets] + [Path(a) for a in nro_assets]
        verify_remote_release_assets(dbi_ver, local_assets_to_verify, min_threshold)


def cmd_check() -> None:
    """Check dictionary integrity against source CSV and blocks.json, and verify binary sizes"""
    print("\n" + "="*60 + "\n  STEP: check\n" + "="*60)
    
    ua_path = DATA_DIR / "ua.csv"
    ua_originals = []
    if ua_path.exists():
        with open(ua_path, "r", encoding="utf-8-sig") as f:
            for row in csv.reader(f):
                if row:
                    ua_originals.append(tokenize(row[0]))
                    
    wb = open_or_create_workbook()
    ws = wb[SHEET_NAME]
    header = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    col_map = {h: i + 1 for i, h in enumerate(header) if h}
    
    dict_originals = set()
    for row in range(2, ws.max_row + 1):
        v = ws.cell(row, col_map["Original"]).value
        if v:
            dict_originals.add(str(v))
            
    mismatches = 0
    for k in ua_originals:
        if k not in dict_originals:
            print(f"  [ERROR] Source key missing or altered in dictionary: {repr(k)}")
            mismatches += 1
            
    blocks = load_blocks()
    if blocks:
        for bid, patterns in blocks.items():
            for pat in patterns:
                if pat not in dict_originals:
                    print(f"  [ERROR] Block {bid} string missing in dictionary: {repr(pat)}")
                    mismatches += 1

    # Check binary sizes
    print("\n  [CHECK] Verifying translation binary sizes...")
    min_threshold = get_translation_size_threshold()
    print(f"  Size threshold (half of minimum valid size): {min_threshold} bytes ({round(min_threshold / 1024, 2)} KB)")

    output_bins = list(OUTPUT_DIR.glob("translation_*.bin"))
    if not output_bins:
        print("  [WARN] No translation binaries in output/. Run 'build' or 'export' first.")
    else:
        for ob in sorted(output_bins):
            sz = ob.stat().st_size
            sz_kb = round(sz / 1024, 2)
            if sz < min_threshold:
                print(f"  [ERROR] output/{ob.name}: {sz} bytes ({sz_kb} KB) < threshold {min_threshold} bytes! Needs regeneration.")
                mismatches += 1
            else:
                print(f"  [OK] output/{ob.name}: {sz} bytes ({sz_kb} KB)")

    if DIST_DIR.exists():
        dist_bins = list(DIST_DIR.glob("*/translation.bin"))
        for db in sorted(dist_bins):
            sz = db.stat().st_size
            sz_kb = round(sz / 1024, 2)
            lang_name = db.parent.name
            if sz < min_threshold:
                print(f"  [ERROR] dist/{lang_name}/translation.bin: {sz} bytes ({sz_kb} KB) < threshold {min_threshold} bytes! Needs regeneration.")
                mismatches += 1
            else:
                print(f"  [OK] dist/{lang_name}/translation.bin: {sz} bytes ({sz_kb} KB)")
                
    if mismatches == 0:
        print("\n  [OK] Health check passed successfully! All strings match and all binaries meet size requirements.")
    else:
        print(f"\n  [FAIL] Health check failed with {mismatches} issues.")


COMMANDS = {
    "sync": cmd_sync,
    "translate": cmd_translate,
    "shadok": cmd_shadok,
    "validate": cmd_validate,
    "align": cmd_align,
    "export": cmd_export,
    "build": cmd_build,
    "dist": cmd_dist,
    "clear": cmd_clear,
    "deploy": cmd_deploy,
    "check": cmd_check,
    "test": lambda: cmd_test(),
}


def cmd_all() -> None:
    for name in ("sync", "translate", "align", "validate", "export", "build", "dist"):
        print(f"\n{'='*60}\n  STEP: {name}\n{'='*60}")
        COMMANDS[name]()


def cmd_test() -> None:
    """Run all steps except deploy (sync, translate, align, validate, export, build, dist)."""
    for name in ("sync", "translate", "align", "validate", "export", "build", "dist"):
        print(f"\n{'='*60}\n  STEP: {name}\n{'='*60}")
        COMMANDS[name]()
    print(f"\n{'='*60}\n  TEST COMPLETE\n{'='*60}")
    print("All steps completed successfully. Ready for deployment.")
    print("To deploy, run: python -m src.main deploy")


def cmd_help() -> None:
    """Display all available commands with descriptions."""
    print("\n" + "="*60)
    print("  DBI TRANSLATION PIPELINE - Available Commands")
    print("="*60)
    print("\nUsage: python -m src.main <command> [command2 ...] [options]\n")
    print("Commands:")
    print("  sync        - Sync ua.csv into dictionary.xlsx")
    print("  translate   - Translate missing cells via AI")
    print("  shadok      - Localize Shadok parody block via AI (manual)")
    print("                Up to 3 attempts/lang; stricter prompt each retry")
    print("  validate    - Validate all translations")
    print("  align       - Align colons in blocks by longest line")
    print("  export      - Export per-language CSVs")
    print("  build       - Build .bin files from CSVs")
    print("  dist        - Organize NRO and bins into dist folders")
    print("  clear       - Clear all translations for a language")
    print("                Usage: python -m src.main clear <lang_code>")
    print("  deploy      - Commit, push and create GitHub release")
    print("  check       - Check dictionary integrity")
    print("  test        - Run all steps except deploy")
    print("  all         - Run full pipeline (sync → dist)")
    print("  help        - Show this help message")
    print("\nOptions:")
    print("  -f, --force      Force re-translate all strings (including Shadok blocks)")
    print("  --pad-only       With shadok: blank trailing slots only (no AI)")
    print("  --langs a,b      With shadok: only these language codes")
    print("\nExamples:")
    print("  python -m src.main sync")
    print("  python -m src.main translate -f")
    print("  python -m src.main shadok -f")
    print("  python -m src.main shadok --pad-only")
    print("  python -m src.main shadok --langs de,tr -f")
    print("  python -m src.main validate align export build dist")
    print("  python -m src.main clear ua")
    print("  python -m src.main all")
    print("="*60 + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="DBI Translation Pipeline", add_help=False)
    parser.add_argument("commands", nargs="*", help="Pipeline steps to run")
    parser.add_argument("-f", "--force", action="store_true", help="Force re-translate all strings")
    parser.add_argument(
        "--pad-only",
        action="store_true",
        help="With shadok: blank trailing slots only (no AI)",
    )
    parser.add_argument(
        "--langs",
        default="",
        help="With shadok: comma-separated language codes to process (default: all)",
    )
    parser.add_argument("-h", "--help", action="store_true", help="Show help message")
    args = parser.parse_args()
    # cmd_shadok reads these via env / sys.argv (flags must be registered above
    # so argparse does not reject them before the command runs).
    os.environ["DBI_SHADOK_LANGS"] = args.langs.strip()
    if args.force:
        os.environ["DBI_SHADOK_FORCE"] = "1"
        if "-f" not in sys.argv and "--force" not in sys.argv:
            sys.argv.append("-f")
    if args.pad_only and "--pad-only" not in sys.argv:
        sys.argv.append("--pad-only")

    if args.help or not args.commands or (len(args.commands) == 1 and args.commands[0] == "help"):
        cmd_help()
        return 0

    # Validate commands
    valid_commands = {*COMMANDS.keys(), "all", "help"}
    for cmd in args.commands:
        if cmd not in valid_commands and cmd not in load_languages():
            print(f"Error: Unknown command '{cmd}'")
            print(f"Valid commands: {', '.join(sorted(valid_commands))}")
            return 1

    # Clear log at every start
    log_path = ROOT / "logs" / "ai_proxy.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    from datetime import datetime, timezone
    with open(log_path, "w", encoding="utf-8") as f:
        f.write(f"--- SESSION: {' '.join(args.commands)} | {datetime.now(timezone.utc).isoformat()} ---\n")

    # Execute commands sequentially
    for i, cmd in enumerate(args.commands):
        if len(args.commands) > 1:
            print(f"\n{'='*60}\n  STEP {i+1}/{len(args.commands)}: {cmd}\n{'='*60}")

        if cmd == "all":
            cmd_all()
        elif cmd == "clear":
            # For clear command, next argument should be language code
            if i + 1 >= len(args.commands):
                print("Error: 'clear' command requires a language code (e.g., 'ua')")
                return 1
            lang_code = args.commands[i + 1]
            cmd_clear(lang_code)
            # Skip next argument as it was the language code
            args.commands[i + 1] = None
        elif cmd is None:
            # Skip (was consumed as language code for clear)
            continue
        else:
            COMMANDS[cmd]()

    return 0


if __name__ == "__main__":
    sys.exit(main())
