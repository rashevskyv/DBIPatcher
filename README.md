# 💎 DBI Patcher: Universal Localization

[English](README.md) | [Español](README_ES.md)

[![GitHub release (latest by date)](https://img.shields.io/github/v/release/rashevskyv/DBIPatcher)](https://github.com/rashevskyv/DBIPatcher/releases)
[![GitHub downloads](https://img.shields.io/github/downloads/rashevskyv/DBIPatcher/total)](https://github.com/rashevskyv/DBIPatcher/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

An advanced, AI-powered localization engine for [DBI](https://github.com/rashevskyv/dbi) — the ultimate Nintendo Switch homebrew tool. This project provides high-quality translations for 22+ languages, ensuring that every Switch user can enjoy DBI in their native tongue.

---

## 🌟 Features

- **🤖 AI-Powered Precision**: Uses **Claude 3.5 Sonnet** (via OmniRoad) or **gemini-3.6-flash** (via Web2API) to provide context-aware, literary-grade translations.
- **🌍 23+ Languages**: Comprehensive support from Ukrainian to Japanese, with automatic English fallbacks.
- **📏 Visual Perfection**: Smart alignment engine that ensures colons and brackets match the original UI layout.
- **✅ Strict Validation**: Automated checks for token preservation (`[[LF]]`, `[[TAB]]`), bracket balance, and placeholder integrity.
- **🚀 One-Click Deploy**: Fully automated pipeline from translation to GitHub Release.

---

## 🛠️ Supported Languages

| Code | Language | Code | Language |
| :--- | :--- | :--- | :--- |
| **UA** | Ukrainian | **EN** | English (US) |
| **BE** | Belarusian | **ENGB** | English (UK) |
| **PL** | Polish | **DE** | German |
| **FR** | French | **FRCA** | French (Canada) |
| **IT** | Italian | **ES** | Spanish (Spain) |
| **JP** | Japanese | **ES419** | Spanish (Latin America) |
| **KR** | Korean | **PT** | Portuguese (Portugal) |
| **ZHCN** | Simplified Chinese | **PTBR** | Portuguese (Brazil) |
| **ZHTW** | Traditional Chinese | **NL** | Dutch |
| **KK** | Kazakh | **ET** | Estonian |
| **LT** | Lithuanian | **LV** | Latvian |
| **TR** | Turkish | **ID** | Indonesian |
| **HU** | Hungarian | **AR** | Arabic |
| **TH** | Thai | | |

---

## 📥 Installation

1. Go to the [Latest Release](https://github.com/rashevskyv/DBIPatcher/releases/latest).
2. Download the compatible **`DBI.nro`** and the `translation_XX.bin` for your language.
3. **Rename** the translation file to `translation.bin` (it must be exactly this name). Windows hides known file extensions by default, so check that the file did not become `translation.bin.bin`.
4. Place both files (`DBI.nro` and `translation.bin`) in `/switch/DBI/` on your SD card. DBI reads the translation only from `/switch/DBI/translation.bin`, wherever `DBI.nro` is started from.
5. Check the version line in DBI. It must show your language, for example `921-en`. If it shows `921-ru`, the translation file was not loaded, or another copy of DBI was started.

> [!CAUTION]
> These translations are **strictly compatible only with the version of DBI provided in the release assets**. Using them with other versions of DBI may lead to layout issues or crashes.

---

## 🏗️ For Developers: Pipeline Usage

If you want to run the patcher locally:

### Prerequisites
- Python 3.12+
- GitHub CLI (`gh`) for deployment
- Access to Claude 3.5 API (via proxy)

### Local setup
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

### Translation quality checks
```powershell
# Validate the Spanish (Latin America) CSV and its binary output
python -m unittest discover -s tests -v

# Build only the ES-419 translation
python scripts/build_translation_bin.py translations/es419.csv -o output/translation_es419.bin

# Synchronize reviewed ES-419 strings with the master dictionary
python scripts/import_translation_csv.py es419
```

### DBI NRO Patching
To patch a pristine `DBI.nro` (905 or 912 Russian release) to support external runtime translations:
- Requires **Python 3.10+** with `keystone-engine==0.9.2`, `capstone==5.0.9`, and `zstandard>=0.23,<1`.
- Uses the runtime-translation engine vendored in [`vendor/dbi_translate/`](vendor/dbi_translate/) (originally [0xroast/dbi-translate](https://github.com/0xroast/dbi-translate); see [UPSTREAM.md](UPSTREAM.md) for the local changes).
- Detects the DBI version from the input SHA-256 and rejects any other file.
- Translates long status lines up to 256 bytes, including 24-bit RGB ANSI color sequences.
- Automatically repairs embedded Cyrillic font glyphs (`Є`, `І`, `Ї`, `є`, `і`, `ї`) used by Ukrainian, Belarusian, and Kazakh translations directly in the shared patched NRO.

```powershell
python scripts/patch_dbi.py --nro /path/to/DBI.912.ru.nro --output DBI.912.ru_patched.nro
```

Porting the patch to a new DBI release: see [docs/PORTING.md](docs/PORTING.md) (findings, pitfalls, `tools/porting/find_sites.py`).

### Quick Start Launcher (`run.bat` / `menu.py`)
On Windows, double-click `run.bat` (or run `python menu.py`) in the repository root to launch an interactive terminal menu with checkbox selection:
- `all` encompasses all build, localization, and test steps (`sync`, `translate`, `shadok`, `align`, `validate`, `export`, `build`, `dist`, `check`, `test`), visually indented under `all`.
- `deploy` and `clear` are standalone operations.
- Actions always run in a canonical, safe pipeline order regardless of selection sequence.
- **CLI Argument Forwarding**: `run.bat` supports command-line arguments (e.g. `.\run.bat shadok -f` for forced Shadok re-translation, `.\run.bat all`, `.\run.bat check`). When run without arguments, it launches the interactive menu.
- **Smart Shadok Skip**: `shadok` skips already completed language blocks automatically to prevent redundant re-translations during full pipeline runs. Use `-f` / `--force` to force re-translation.

### Commands
```powershell
# Interactive menu launcher
.\run.bat

# Run the full test cycle (sync, translate, align, validate, build)
python -m src.main test

# Check dictionary integrity and translation binary sizes
python -m src.main check

# Deploy a new version (Commit, Push, GitHub Release with size verification)
python -m src.main deploy

# Individual steps
python -m src.main sync       # Update dictionary from source CSVs
# Web2API translates independent rows concurrently; default is 4 workers (1..8).
$env:DBI_TRANSLATE_WORKERS=4; python -m src.main translate
python -m src.main align      # Fix UI alignment for specific blocks
python -m src.main validate   # Verify data integrity
python -m src.main export     # Export per-language CSVs & compile binaries
python -m src.main build      # Generate binary .bin files (with auto-regeneration if undersized)
python -m src.main dist       # Organize per-language dist/ folders (with size verification)
```

### 🛡️ Translation Binary Size Protection
The pipeline automatically protects against corrupt or incomplete translations:
- Computes minimum expected binary size dynamically (half of the smallest valid translation, ~330 KB). Any file under 100 KB or below this threshold is treated as an error.
- Undersized binaries are automatically re-exported from `data/dictionary.xlsx` and rebuilt on the fly during `build`, `dist`, and `deploy`.
- During deployment, uploaded assets are verified directly against GitHub Release metadata (`gh release view --json assets`) to confirm that all uploaded files match local sizes and exceed the size threshold.


---

## ⚠️ Known Issues

- ~~**Hardcoded Strings**: Some interface elements are hardcoded within the DBI binary and cannot be localized via `translation.bin`. For example, confirmation prompts may still display in Russian: **Да** (Yes) and **Нет** (No).~~ ✅ Fixed!
- ~~**Shadok Fables**: Satirical blocks use intentional adapted parody localization (not literal DBI Shadok translation) via `python -m src.main shadok`.~~ ✅ Fixed!
- ~~**System Language Names**: Names of languages in the DBI settings menu are hardcoded in the binary.~~ ✅ Fixed!
- ~~**Launcher Compatibility**: Translations have been tested exclusively on [Kefir](https://github.com/rashevskyv/kefir). On Kefir, the translation works successfully regardless of whether DBI is launched via [Sphaira](https://github.com/ITotalJustice/sphaira) or [nx-hbmenu](https://github.com/switchbrew/nx-hbmenu/releases/). If you experience issues with translations not applying on other custom firmwares, please refer to [#12](https://github.com/rashevskyv/DBIPatcher/issues/12).~~ ✅ Fixed!

---

## 🤝 Contributing

Translations are stored in the `translations/` directory as CSV files. To improve a translation:
1. Fork the repo.
2. Edit the `.csv` for your language.
3. Submit a Pull Request!

Spanish (Latin America) contributions should follow the
[ES-419 style guide](docs/es419-style-guide.md).

---

## 📜 Credits

- **DBI Creator**: [duckbill](https://github.com/rashevskyv/dbi)
- **Localization Engine**: [tg:@buinich_bohdan](https://github.com/rashevskyv)
- **Assembly Patcher**: [0xroast/dbi-translate](https://github.com/0xroast/dbi-translate) (vendored in `vendor/dbi_translate/`)
- **Contributors**: [supakiat2018](https://github.com/supakiat2018) (Thai localization and font in [#38](https://github.com/rashevskyv/DBIPatcher/issues/38)), [isloome](https://github.com/isloome) (Arabic localization in [#37](https://github.com/rashevskyv/DBIPatcher/pull/37)), [oldman63](https://github.com/oldman63) (Hungarian localization in [#36](https://github.com/rashevskyv/DBIPatcher/pull/36), activity log report in [#35](https://github.com/rashevskyv/DBIPatcher/issues/35)), [aldokeita](https://github.com/aldokeita) (Indonesian localization in [#24](https://github.com/rashevskyv/DBIPatcher/pull/24), missing DBI 905 source strings in [#26](https://github.com/rashevskyv/DBIPatcher/pull/26), colored status lines & gate research in [#25](https://github.com/rashevskyv/DBIPatcher/issues/25))
- **Special Thanks**: Claude 3.5 Sonnet for the heavy lifting.

> *Created with ❤️ for the Switch community.*
