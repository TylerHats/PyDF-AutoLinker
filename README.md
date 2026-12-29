# PyDF-AutoLinker

A lightweight, cross-platform Python post-processing utility for PDFs with standard text frames.

This script runs a three-pass post-processing pipeline using PyMuPDF, Pillow, MozJPEG (`jpeglib`), and `qpdf`. It takes a single "flat" source PDF and automatically outputs a hyperlinked & web-optimized digital edition, a clean preflighted print edition, and a scaled/shimmied print-on-demand edition—either from the terminal or via a built-in progress window when double-clicked.

## ✨ Features

This script runs in three automated passes:

**Pass 1: The Digital / Web Version (`-Online.pdf`)**
- **Smart URL & Email Injection:** Scans the document and draws physical, native PDF link annotations over text URLs and emails without altering text formatting.
- **Line-Wrap & Gap Detection:** Intelligently stitches URLs back together even if broken across multiple lines, soft-hyphens, or layout gaps.
- **Web Image Optimization:** Measures each image's largest rendered placement across the document, downsamples images over **165 PPI** to **150 PPI**, converts CMYK to sRGB while stripping heavy ICC profiles, preserves alpha transparency (`SMask`), and re-encodes with **MozJPEG 4.0.3** (keeping originals untouched whenever they are already smaller, such as flat PNG logos).
- **Fast Web View:** Purges replaced image streams (`garbage=4`, `deflate`, `clean`) and linearizes the file with `qpdf` so pages stream immediately in web viewers.

**Pass 2: The Print-Optimized Version (`-Print.pdf`)**
- **Clean Press Output (100% Scale):** Strips any stray interactive links, annotations, or form widgets while preserving `/OutputIntents`, `TrimBox`, `BleedBox`, and embedded ICC color profiles.
- **Print-Safe 300 PPI Cap:** Downsamples oversized images above **330 PPI** down to **300 PPI** without stripping color profiles (baseline 4:4:4 JPEG at `q=94` for RGB/Gray; lossless `FlateDecode` for CMYK when smaller to avoid RIP color-inversion bugs).
- **Lossless Deduplication:** Deduplicates shared fonts and objects (`garbage=4`, `deflate`) without re-compressing compliant images.
- **Automated Print Preflight Report:** Audits the print PDF and flags unembedded fonts, spot/Pantone color spaces (`/Separation`, `/DeviceN`), low-resolution images (`< 200 PPI` with page numbers), RGB images, inconsistent page dimensions, page-count parity (even / multiple of 4), missing `/OutputIntents`, and files exceeding upload size caps (default `300 MB`).

**Pass 3: The Print-On-Demand Version (`-OnDemand.pdf`)**
- **Inherits Pass 2 Optimizations:** Built directly from `-Print.pdf` so `/OutputIntents`, `TrimBox`/`BleedBox`, and image/object optimizations carry over cleanly.
- **Automated Scaling:** Scales every page to **98%** to fit within tighter POD content margins.
- **Shimmy:** Automatically pushes odd pages flush-left and even pages flush-right to account for binding bleed on standard 8.5x11 layouts.

**Automatic Progress & Error GUI**
- Launching via double-click in a file manager opens a lightweight cross-platform window showing the detected filename, current step, progress bar, color-coded preflight warnings/errors, and an **Exit** button. Running from a terminal stays pure CLI.

## ⚙️ Prerequisites

This script requires **Python 3**, **`qpdf`**, **`tkinter`** (included with Python on Windows/macOS; installed via `python3-tk` on Debian/Ubuntu), and the Python libraries **`pymupdf`**, **`pillow`**, **`jpeglib`**, and **`numpy`**.

**Debian / Ubuntu (one-line install):**
```bash
sudo apt update && sudo apt install -y python3-pip python3-tk qpdf && pip3 install --break-system-packages --upgrade pymupdf "pillow>=11.3" jpeglib numpy
```

**macOS (Homebrew):**
```bash
brew install qpdf && pip3 install pymupdf pillow jpeglib numpy
```

**Windows:**
```powershell
winget install QPDF.QPDF
pip install pymupdf pillow jpeglib numpy
```

## 🚀 Usage

1. Place `PyDFAL.py` into a dedicated folder.
2. Export your final, flat PDF and place it in the same folder.
   - **Important:** Ensure there is only *one* source PDF in this folder at a time so the script knows which file to process.
   - Only files ending in lowercase `.pdf` count, and any file with `Online`, `Print`, or `OnDemand` in its name is skipped (so earlier outputs are ignored, though a source named e.g. `OnlineGuide.pdf` or `PrintDraft.pdf` would be skipped too). If no source PDF or more than one is found, the script stops with an error.
3. Run the script.

**To run via Terminal:**
Navigate to the folder and run:
```bash
python3 PyDFAL.py
```
*(Optional flags: pass `--gui` to force the progress window from a terminal, or `--cli` to force console output.)*

**To run via GUI (Double-Click in Linux):**
1. Right-click `PyDFAL.py` and go to **Properties**.
2. Under **Permissions**, check the box that says **Is executable**.
3. Double-click the file in your file manager to open the progress window and run all three passes.

*The script always looks for the source PDF in **its own folder**, regardless of the directory you launch it from, so double-clicking, `python3 /path/to/PyDFAL.py`, and running from inside the folder all behave the same.*

## 📂 Output

If your source file is named `MyFile.pdf`, the script leaves your original file untouched and generates three new files in the same directory:
- `MyFile-Online.pdf` — Hyperlinked, 150 PPI sRGB/MozJPEG web-optimized, and linearized for Fast Web View
- `MyFile-Print.pdf` — Unscaled (100%), print-optimized, preflight-checked press PDF
- `MyFile-OnDemand.pdf` — Scaled (98%) and shimmied print-on-demand PDF

## 🔧 Configuration

Common options can be adjusted directly in the `# --- SETTINGS ---` block at the top of `PyDFAL.py`:
- `DEBUG_MODE`: Draws thin red boxes around every injected link in `-Online.pdf`.
- `ONLINE_SUFFIX` / `PRINT_SUFFIX` / `ONDEMAND_SUFFIX`: Customize output filename suffixes (also used as skip filters).
- `WEB_TARGET_DPI` / `WEB_DPI_THRESHOLD` / `WEB_JPEG_QUALITY`: Control Pass 1 web image compression.
- `PRINT_CAP_OVERSIZED_DPI` / `PRINT_MIN_DPI_WARN` / `PRINT_MAX_SIZE_MB` / `WARN_ON_RGB_IN_PRINT`: Tune Pass 2 print capping and preflight thresholds.
- `ONDEMAND_TRIM_INSET_IN`: Set to `(top, bottom, outside, inside)` in inches (e.g. `(0.125, 0.125, 0.25, 0.0)`) to write an explicit `TrimBox` on `-OnDemand.pdf`, or leave as `None` to preserve source boxes.

## ⚠️ Known Limitations & Testing Notes

- **Debug Mode:** Setting `DEBUG_MODE = True` in `PyDFAL.py` surrounds all automatically placed links in `*-Online.pdf` with a thin red box so you can verify URL and email placement before committing a final file.
- **Browser "Helpfulness":** Modern web browsers (like Chrome and Edge) automatically detect text that looks like a URL and temporarily turn it into a clickable link. **Do not use Chrome to test if this script worked.** Chrome's fake links will mask the real ones. To verify the physical PDF link annotations were generated correctly, use a dedicated PDF reader like **Okular**, **Adobe Acrobat**, or **Foxit**, and turn off "Automatic Link Detection" in the settings.
- **Regex Boundaries:** The script uses strict rules to prevent accidentally turning normal sentences into URLs, relying heavily on standard URL punctuation (`/`, `.`, `-`, `_`, `?`, `=`, `&`). Highly unusual URLs or completely unformatted text blocks with no spacing may require manual review.
- **Oversized CMYK JPEGs in Print:** If your source PDF contains CMYK JPEGs above 330 PPI that cannot be stored smaller as lossless `FlateDecode`, Pass 2 leaves them untouched to avoid RIP color-inversion issues and logs a note. For the smallest print files, cap **Maximum Image Resolution** to `300 dpi` directly in your layout software's PDF export settings.

---

## License

Copyright (C) 2026 Tyler Hatfield.

Released under the **GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`)** — see [LICENSE](LICENSE).

### Third-Party Dependencies
- **PyMuPDF (`pymupdf`):** Dual-licensed under GNU AGPL v3.0 or Artifex Commercial License.
- **Pillow (`pillow`):** MIT-CMU License.
- **jpeglib (MozJPEG):** Mozilla Public License 2.0 (`MPL-2.0`).
- **NumPy (`numpy`):** BSD 3-Clause License (plus bundled components under 0BSD/MIT/CC0-1.0).
- **`qpdf` (external CLI):** Apache License 2.0.

---

### How this project is built:
_I'm not a classically trained developer. I'm more of a project architect and manager. I work with several AI agents to build out code bases, fix bugs and maintain my projects. I take great care in their design, testing and hardening, though my lack of a traditional software background may show from time to time, so I appreciate all feedback! Everything I post in issues, PRs, emails or chat messages is written directly by me, never an agent._
