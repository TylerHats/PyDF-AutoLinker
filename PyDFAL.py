#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Tyler Hatfield
import atexit
import concurrent.futures
import io
import math
import multiprocessing
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zlib

# --- SETTINGS ---
DEBUG_MODE = False
MAX_WORKERS = os.cpu_count() or 4  # Uses all CPU threads by default

ONLINE_SUFFIX = "Online"        # e.g., MyFile-Online.pdf
PRINT_SUFFIX = "Print"          # e.g., MyFile-Print.pdf
ONDEMAND_SUFFIX = "OnDemand"    # e.g., MyFile-OnDemand.pdf
COVER_SUFFIX = "Cover"          # e.g., MyFile-Cover.jpg & MyFile-Cover.avif (or .webp)

# Pass 1: Online Web Optimization
WEB_TARGET_DPI = 150            # Target effective DPI (120-150 ideal for web)
WEB_DPI_THRESHOLD = 165         # Only downsample images exceeding this effective DPI
WEB_JPEG_QUALITY = 78           # MozJPEG quality (75-82 balances sharpness & size)

# Pass 2 & 3: Print Optimization & Preflight
PRINT_CAP_OVERSIZED_DPI = True  # Downsample images above PRINT_DPI_THRESHOLD down to 300 PPI
PRINT_TARGET_DPI = 300
PRINT_DPI_THRESHOLD = 330
PRINT_RGB_JPEG_QUALITY = 94     # Baseline 4:4:4 JPEG for oversized RGB/Gray print images
PRINT_MIN_DPI_WARN = 200        # Preflight warning threshold for low-res images
PRINT_MAX_SIZE_MB = 300         # Preflight warning threshold for POD upload caps (e.g., MagCloud)
WARN_ON_RGB_IN_PRINT = True     # Preflight informational note if RGB images are present

# Optional explicit TrimBox inset for Pass 3 (-OnDemand) in inches:
# Set to (top, bottom, outside, inside), e.g. (0.125, 0.125, 0.25, 0.0), or None to preserve source boxes.
ONDEMAND_TRIM_INSET_IN = None

# Pass 4: Cover Image Export (Page 1) — tuned per format for smallest visually lossless files
COVER_DPI = 150                 # 150 DPI = 1275x1650 on 8.5x11 (use 120 for 1020x1320, 200 for 1700x2200)
COVER_USE_TRIMBOX = False       # Set True to crop cover to PDF TrimBox (removes print bleed)
COVER_JPEG_QUALITY = 84         # MozJPEG perceptual sweet spot
COVER_JPEG_SUBSAMPLING = "4:2:0"  # Switch to "4:4:4" only if tiny colored cover text shows fringing
COVER_WEBP_QUALITY = 82         # WebP perceptual sweet spot (method=6)
COVER_AVIF_QUALITY = 65         # AVIF perceptual sweet spot (matches MozJPEG q=84 / WebP q=82)
COVER_AVIF_SUBSAMPLING = "4:2:0"
COVER_AVIF_SPEED = 4            # 0=slowest/smallest, 10=fastest; 4 balances size and encode time

MIN_IMAGE_PIXELS = 64           # Skip tiny icons/sprites smaller than this on both axes

# Check third-party dependencies gracefully so GUI launches can display missing-package errors
MISSING_DEPS = []
try:
    import pymupdf as fitz
    fitz.TOOLS.mupdf_display_errors(False)
except ImportError:
    fitz = None
    MISSING_DEPS.append("pymupdf")

try:
    from PIL import Image
    LANCZOS = getattr(Image, "Resampling", Image).LANCZOS
    Image.init()
    if "AVIF" not in Image.SAVE:
        try:
            import pillow_avif  # noqa: F401  # Fallback for Pillow < 11.3
            Image.init()
        except ImportError:
            pass
except ImportError:
    Image = None
    LANCZOS = None
    MISSING_DEPS.append("pillow>=11.3")

try:
    import jpeglib
    import numpy as np
    jpeglib.version.set("mozjpeg403")
except ImportError:
    jpeglib = None
    np = None
    MISSING_DEPS.append("jpeglib")


# Per-worker read-only PDF handle (opened against the local RAM/temp copy)
_WORKER_DOC = None

_PDF_TOK_RE = re.compile(
    r"%[^\r\n]*|\(|<<|>>|<[0-9A-Fa-f\s]*>|\[|\]|/[^\s()<>[\]{}/%]+|[^\s()<>[\]{}/%]+"
)
_PDF_ID_RE = re.compile(r"\bID(?:\r\n|[\r\n ])")
_PDF_EI_RE = re.compile(r"\sEI(?=[\s()<>[\]{}/%]|$)")
_PDF_NUM_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_PDF_HEX_NAME_RE = re.compile(r"#([0-9A-Fa-f]{2})")


def _close_worker():
    global _WORKER_DOC
    if _WORKER_DOC is not None:
        try:
            _WORKER_DOC.close()
        except Exception:
            pass
        _WORKER_DOC = None


def _init_worker(pdf_path):
    global _WORKER_DOC
    fitz.TOOLS.mupdf_display_errors(False)
    jpeglib.version.set("mozjpeg403")
    _WORKER_DOC = fitz.open(pdf_path)
    atexit.register(_close_worker)


class CancelledError(Exception):
    """Raised when the user clicks Exit while processing is in progress."""


class Reporter:
    """Unified progress/logging interface for both CLI and Tkinter GUI modes."""

    def __init__(self, msg_queue=None, cancel_event=None):
        self.msg_queue = msg_queue
        self.cancel_event = cancel_event

    def check_cancelled(self):
        if self.cancel_event and self.cancel_event.is_set():
            raise CancelledError("Cancelled by user.")

    def set_file(self, filename):
        if self.msg_queue:
            self.msg_queue.put(("file", filename))
        else:
            print(f"Found source file: {filename}")
            print("-" * 48)

    def set_step(self, text):
        if self.msg_queue:
            self.msg_queue.put(("step", text))
        else:
            print(text)

    def set_progress(self, value):
        clamped = max(0.0, min(100.0, float(value)))
        if self.msg_queue:
            self.msg_queue.put(("progress", clamped))

    def log(self, text, level="info"):
        if self.msg_queue:
            self.msg_queue.put(("log", text, level))
        else:
            stream = sys.stderr if level == "error" else sys.stdout
            prefix = "ERROR: " if level == "error" else ("WARNING: " if level == "warn" else "")
            print(f"{prefix}{text}", file=stream)


def subprocess_extra_kwargs():
    """Prevent console windows from flashing on Windows when calling external binaries."""
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def create_local_workspace(source_path):
    """Pick /dev/shm (pure RAM) if it has ample headroom, otherwise local OS temp disk."""
    src_size = os.path.getsize(source_path)
    needed = max(src_size * 6, 512 * 1024 * 1024)

    if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK):
        try:
            if shutil.disk_usage("/dev/shm").free > needed:
                return tempfile.mkdtemp(prefix="pydfal_", dir="/dev/shm"), "RAM (/dev/shm)"
        except OSError:
            pass

    return tempfile.mkdtemp(prefix="pydfal_"), "local temp"


def encode_mozjpeg(pil_img, quality, tmp_path, subsampling="4:2:0"):
    """Encode an RGB or L Pillow image via MozJPEG 4.0.3 (strips ICC/EXIF metadata)."""
    arr = np.ascontiguousarray(pil_img, dtype=np.uint8)
    if arr.ndim == 2:
        arr = arr[:, :, np.newaxis]

    j = jpeglib.from_spatial(arr)
    if arr.shape[2] == 3:
        j.samp_factor = subsampling
    j.write_spatial(tmp_path, qt=quality)

    with open(tmp_path, "rb") as f:
        return f.read()


def encode_print_baseline_jpeg(pil_img, quality):
    """Encode an RGB or L Pillow image as baseline 4:4:4 JPEG for maximum print RIP compatibility."""
    buf = io.BytesIO()
    kwargs = {"format": "JPEG", "quality": quality, "optimize": True, "progressive": False}
    if pil_img.mode == "RGB":
        kwargs["subsampling"] = 0  # 4:4:4 (no chroma subsampling)
    pil_img.save(buf, **kwargs)
    return buf.getvalue()


def _unescape_pdf_name(name):
    if "#" not in name:
        return name
    return _PDF_HEX_NAME_RE.sub(lambda m: chr(int(m.group(1), 16)), name)


def _get_form_matrix(doc, form_xref):
    ktype, kval = doc.xref_get_key(form_xref, "Matrix")
    if ktype == "xref":
        m = re.match(r"(\d+)", kval)
        if m:
            kval = doc.xref_object(int(m.group(1)), compressed=True)
    if kval and "[" in kval:
        nums = [float(x) for x in _PDF_NUM_RE.findall(kval)]
        if len(nums) == 6:
            return fitz.Matrix(*nums)
    return fitz.Matrix(1, 0, 0, 1, 0, 0)


def _worker_scan_pages(page_indices):
    """Zero-decode layout scanner: tracks PDF q/Q/cm/Do transforms without extracting or hashing images."""
    doc = _WORKER_DOC
    smask_map = {}
    smask_parents = {}
    max_render_in = {}
    xref_pages = {}
    xref_dims = {}
    form_matrix_cache = {}
    form_stream_cache = {}

    for page_idx in page_indices:
        page = doc[page_idx]
        pno = page_idx + 1

        images_by_owner = {}
        forms_by_owner = {}
        name_img_sets = {}
        name_form_sets = {}

        for img in page.get_images(full=True):
            xref, smask, w, h, bpc, cs_name = img[0], img[1], img[2], img[3], img[4], img[5]
            name = img[7].lstrip("/")
            referencer = img[9] if len(img) > 9 else 0
            if xref <= 0:
                continue
            smask_map[xref] = smask
            if smask > 0:
                smask_parents.setdefault(smask, set()).add(xref)
            xref_dims[xref] = (w, h, bpc, cs_name)
            if name:
                images_by_owner.setdefault(referencer, {})[name] = xref
                name_img_sets.setdefault(name, set()).add(xref)

        for xo in page.get_xobjects():
            fxref = xo[0]
            fname = xo[1].lstrip("/")
            invoker = xo[2]
            if fxref > 0 and fname:
                forms_by_owner.setdefault(invoker, {})[fname] = fxref
                name_form_sets.setdefault(fname, set()).add(fxref)

        # Unambiguous fallbacks for inherited/shared /Resources dicts
        fallback_images = {k: next(iter(v)) for k, v in name_img_sets.items() if len(v) == 1}
        fallback_forms = {k: next(iter(v)) for k, v in name_form_sets.items() if len(v) == 1}

        def walk_stream(stream_bytes, init_ctm, scope_stack, active_forms):
            if not stream_bytes:
                return
            text = stream_bytes.decode("latin-1")
            ctm = init_ctm
            ctm_stack = []
            operands = []
            pos = 0
            n = len(text)

            while pos < n:
                m = _PDF_TOK_RE.search(text, pos)
                if not m:
                    break
                tok = m.group(0)
                pos = m.end()

                c0 = tok[0]
                if c0 == "%":
                    continue
                if tok == "(":
                    depth = 1
                    while pos < n and depth > 0:
                        ch = text[pos]
                        if ch == "\\":
                            pos += 2
                            continue
                        if ch == "(":
                            depth += 1
                        elif ch == ")":
                            depth -= 1
                        pos += 1
                    operands.clear()
                    continue
                if tok == "BI":
                    id_m = _PDF_ID_RE.search(text, pos)
                    if id_m:
                        ei_m = _PDF_EI_RE.search(text, id_m.end())
                        pos = ei_m.end() if ei_m else n
                    operands.clear()
                    continue

                if tok == "q":
                    ctm_stack.append(ctm)
                    operands.clear()
                elif tok == "Q":
                    if ctm_stack:
                        ctm = ctm_stack.pop()
                    operands.clear()
                elif tok == "cm":
                    if len(operands) >= 6:
                        try:
                            a, b, c, d, e, f = (float(x) for x in operands[-6:])
                            ctm = fitz.Matrix(a, b, c, d, e, f) * ctm
                        except ValueError:
                            pass
                    operands.clear()
                elif tok == "Do":
                    if operands and operands[-1].startswith("/"):
                        name = _unescape_pdf_name(operands[-1][1:])
                        img_xref = None
                        form_xref = None
                        for owner in reversed(scope_stack):
                            img_xref = images_by_owner.get(owner, {}).get(name)
                            if img_xref is not None:
                                break
                            form_xref = forms_by_owner.get(owner, {}).get(name)
                            if form_xref is not None:
                                break
                        if img_xref is None and form_xref is None:
                            img_xref = fallback_images.get(name)
                            if img_xref is None:
                                form_xref = fallback_forms.get(name)

                        if img_xref is not None:
                            w_pt = math.hypot(ctm.a, ctm.b)
                            h_pt = math.hypot(ctm.c, ctm.d)
                            if w_pt > 0 and h_pt > 0:
                                xref_pages.setdefault(img_xref, set()).add(pno)
                                prev_w, prev_h = max_render_in.get(img_xref, (0.0, 0.0))
                                max_render_in[img_xref] = (
                                    max(prev_w, w_pt / 72.0),
                                    max(prev_h, h_pt / 72.0),
                                )
                        elif form_xref is not None and form_xref not in active_forms and len(active_forms) < 16:
                            if form_xref not in form_stream_cache:
                                try:
                                    form_stream_cache[form_xref] = doc.xref_stream(form_xref)
                                except Exception:
                                    form_stream_cache[form_xref] = b""
                            if form_xref not in form_matrix_cache:
                                form_matrix_cache[form_xref] = _get_form_matrix(doc, form_xref)
                            f_ctm = form_matrix_cache[form_xref] * ctm
                            walk_stream(
                                form_stream_cache[form_xref],
                                f_ctm,
                                scope_stack + (form_xref,),
                                active_forms | {form_xref},
                            )
                    operands.clear()
                elif c0 == "/" or c0 in "0123456789+-.":
                    operands.append(tok)
                    if len(operands) > 12:
                        del operands[:-8]
                else:
                    operands.clear()

        walk_stream(page.read_contents(), fitz.Matrix(1, 0, 0, 1, 0, 0), (0,), frozenset())

    return (smask_map, smask_parents, max_render_in, xref_pages, xref_dims)


def _worker_resize_smask(doc, smask_xref, new_w, new_h):
    """Decode, resize, and zlib-compress an unshared grayscale SMask inside a worker process."""
    if smask_xref <= 0:
        return None
    try:
        m_pix = fitz.Pixmap(doc, smask_xref)
        if m_pix.alpha:
            m_pix = fitz.Pixmap(m_pix, 0)
        if m_pix.colorspace != fitz.csGRAY:
            m_pix = fitz.Pixmap(fitz.csGRAY, m_pix)
        if (m_pix.width, m_pix.height) == (new_w, new_h):
            return None
        m_img = Image.frombytes("L", (m_pix.width, m_pix.height), m_pix.samples)
        m_pix = None
        m_img = m_img.resize((new_w, new_h), LANCZOS)
        return (smask_xref, zlib.compress(m_img.tobytes()))
    except Exception:
        return None


def _worker_process_web_image(task):
    """Full Pass 1 worker: decode + CMYK->sRGB + Lanczos + MozJPEG 4.0.3 + SMask in parallel."""
    (
        xref,
        max_w_in,
        max_h_in,
        smask_xref,
        smask_unshared,
        dpi_threshold,
        target_dpi,
        jpeg_quality,
        min_pixels,
        tmpdir,
    ) = task

    doc = _WORKER_DOC

    if (
        doc.xref_get_key(xref, "ImageMask")[1].lower() == "true"
        or doc.xref_get_key(xref, "Mask")[0] != "null"
        or doc.xref_get_key(xref, "BitsPerComponent")[1] == "1"
    ):
        return (xref, "skip", None)

    pix = fitz.Pixmap(doc, xref)
    orig_w, orig_h = pix.width, pix.height

    if orig_w < min_pixels and orig_h < min_pixels:
        return (xref, "skip", None)

    if (
        smask_xref > 0
        and pix.colorspace
        and pix.colorspace.n == 4
        and doc.xref_get_key(smask_xref, "Matte")[0] != "null"
    ):
        return (xref, "skip", None)

    if pix.alpha:
        pix = fitz.Pixmap(pix, 0)

    if pix.colorspace and pix.colorspace.n == 1:
        target_mode, pdf_cs = "L", "/DeviceGray"
        if pix.colorspace != fitz.csGRAY:
            pix = fitz.Pixmap(fitz.csGRAY, pix)
    else:
        target_mode, pdf_cs = "RGB", "/DeviceRGB"
        if pix.colorspace != fitz.csRGB:
            pix = fitz.Pixmap(fitz.csRGB, pix)

    pil_img = Image.frombytes(target_mode, (orig_w, orig_h), pix.samples)
    pix = None

    eff_dpi = min(orig_w / max_w_in, orig_h / max_h_in)
    new_w, new_h = orig_w, orig_h
    was_downsampled = False

    if eff_dpi > dpi_threshold:
        scale = target_dpi / eff_dpi
        new_w = max(1, round(orig_w * scale))
        new_h = max(1, round(orig_h * scale))
        if new_w < orig_w or new_h < orig_h:
            pil_img = pil_img.resize((new_w, new_h), LANCZOS)
            was_downsampled = True

    tmp_jpg = os.path.join(tmpdir, f"web_{os.getpid()}.jpg")
    jpeg_bytes = encode_mozjpeg(pil_img, jpeg_quality, tmp_jpg, subsampling="4:2:0")

    orig_stream_len = len(doc.xref_stream_raw(xref))
    orig_cs = doc.xref_get_key(xref, "ColorSpace")[1]
    needs_cs_cleanup = orig_cs not in ("/DeviceRGB", "/DeviceGray")

    if not needs_cs_cleanup and len(jpeg_bytes) >= orig_stream_len:
        return (xref, "skip", None)

    smask_out = _worker_resize_smask(doc, smask_xref, new_w, new_h) if (was_downsampled and smask_unshared) else None
    return (xref, "ok", (jpeg_bytes, new_w, new_h, pdf_cs, was_downsampled, smask_out))


def _worker_process_print_image(task):
    """Full Pass 2 worker: header DPI check -> parallel decode + Lanczos + print-safe re-encode."""
    (
        xref,
        max_w_in,
        max_h_in,
        smask_xref,
        smask_unshared,
        dpi_threshold,
        target_dpi,
        jpeg_quality,
        min_pixels,
    ) = task

    doc = _WORKER_DOC

    if (
        doc.xref_get_key(xref, "ImageMask")[1].lower() == "true"
        or doc.xref_get_key(xref, "Mask")[0] != "null"
        or doc.xref_get_key(xref, "BitsPerComponent")[1] == "1"
    ):
        return (xref, "skip", None)

    _, cs_val = doc.xref_get_key(xref, "ColorSpace")
    if "/Indexed" in cs_val or "/Separation" in cs_val or "/DeviceN" in cs_val:
        return (xref, "skip", None)

    if smask_xref > 0 and doc.xref_get_key(smask_xref, "Matte")[0] != "null":
        return (xref, "skip", None)

    # Fast header-only DPI check: avoid decoding compliant (<= 330 PPI) print images at all
    w_key = doc.xref_get_key(xref, "Width")[1]
    h_key = doc.xref_get_key(xref, "Height")[1]
    if w_key.isdigit() and h_key.isdigit():
        hdr_w, hdr_h = int(w_key), int(h_key)
        if hdr_w < min_pixels and hdr_h < min_pixels:
            return (xref, "skip", None)
        if min(hdr_w / max_w_in, hdr_h / max_h_in) <= dpi_threshold:
            return (xref, "skip", None)

    pix = fitz.Pixmap(doc, xref)
    orig_w, orig_h = pix.width, pix.height

    if orig_w < min_pixels and orig_h < min_pixels:
        return (xref, "skip", None)

    eff_dpi = min(orig_w / max_w_in, orig_h / max_h_in)
    if eff_dpi <= dpi_threshold:
        return (xref, "skip", None)

    scale = target_dpi / eff_dpi
    new_w = max(1, round(orig_w * scale))
    new_h = max(1, round(orig_h * scale))
    if new_w >= orig_w and new_h >= orig_h:
        return (xref, "skip", None)

    if pix.alpha:
        pix = fitz.Pixmap(pix, 0)

    n_comp = pix.colorspace.n if pix.colorspace else 0
    orig_stream_len = len(doc.xref_stream_raw(xref))

    if n_comp in (1, 3):
        mode = "L" if n_comp == 1 else "RGB"
        pil_img = Image.frombytes(mode, (orig_w, orig_h), pix.samples)
        pix = None
        pil_img = pil_img.resize((new_w, new_h), LANCZOS)
        new_bytes = encode_print_baseline_jpeg(pil_img, jpeg_quality)
        if len(new_bytes) >= orig_stream_len:
            return (xref, "skip", None)
        smask_out = _worker_resize_smask(doc, smask_xref, new_w, new_h) if smask_unshared else None
        return (xref, "ok", (new_bytes, "/DCTDecode", new_w, new_h, smask_out))

    if n_comp == 4:
        pil_img = Image.frombytes("CMYK", (orig_w, orig_h), pix.samples)
        pix = None
        pil_img = pil_img.resize((new_w, new_h), LANCZOS)
        comp_bytes = zlib.compress(pil_img.tobytes())
        if len(comp_bytes) >= orig_stream_len:
            return (xref, "kept_cmyk", None)
        smask_out = _worker_resize_smask(doc, smask_xref, new_w, new_h) if smask_unshared else None
        return (xref, "ok", (comp_bytes, "/FlateDecode", new_w, new_h, smask_out))

    return (xref, "skip", None)


def _worker_encode_cover(task):
    """CPU-bound Pass 4 worker: encode one cover format (jpg, webp, or avif)."""
    fmt, w, h, rgb_bytes, quality, subsampling, avif_speed, tmpdir = task
    cover_img = Image.frombytes("RGB", (w, h), rgb_bytes)

    if fmt == "jpg":
        tmp_jpg = os.path.join(tmpdir, f"cover_{os.getpid()}.jpg")
        return ("jpg", encode_mozjpeg(cover_img, quality, tmp_jpg, subsampling=subsampling))

    buf = io.BytesIO()
    if fmt == "webp":
        cover_img.save(buf, format="WEBP", quality=quality, method=6)
        return ("webp", buf.getvalue())

    if fmt == "avif":
        cover_img.save(buf, format="AVIF", quality=quality, subsampling=subsampling, speed=avif_speed)
        return ("avif", buf.getvalue())

    raise ValueError(f"Unsupported cover format: {fmt}")


def collect_image_usage_parallel(page_count, executor, reporter, prog_start, prog_end):
    """Scan all pages across all workers ONCE and merge into a reusable layout map."""
    t0 = time.perf_counter()
    reporter.set_step(f"Scanning PDF image layout ({MAX_WORKERS} workers)...")

    if page_count <= 0:
        reporter.set_progress(prog_end)
        return ({}, {}, {}, {}, {})

    chunk_size = max(1, page_count // (MAX_WORKERS * 4))
    chunks = [list(range(i, min(i + chunk_size, page_count))) for i in range(0, page_count, chunk_size)]

    pending = {executor.submit(_worker_scan_pages, c) for c in chunks}
    total = len(pending)
    completed = 0

    smask_map = {}
    smask_parents = {}
    max_render_in = {}
    xref_pages = {}
    xref_dims = {}

    while pending:
        reporter.check_cancelled()
        done, pending = concurrent.futures.wait(
            pending,
            timeout=0.2,
            return_when=concurrent.futures.FIRST_COMPLETED,
        )
        for fut in done:
            s_map, s_par, m_ren, x_pgs, x_dims = fut.result()
            smask_map.update(s_map)
            for sm, parents in s_par.items():
                smask_parents.setdefault(sm, set()).update(parents)
            for xref, (w_in, h_in) in m_ren.items():
                prev_w, prev_h = max_render_in.get(xref, (0.0, 0.0))
                max_render_in[xref] = (max(prev_w, w_in), max(prev_h, h_in))
            for xref, pages in x_pgs.items():
                xref_pages.setdefault(xref, set()).update(pages)
            xref_dims.update(x_dims)

            completed += 1
            reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))

    elapsed = time.perf_counter() - t0
    smask_xrefs = set(smask_parents.keys())
    unique_imgs = sum(1 for x in max_render_in if x not in smask_xrefs)
    reporter.log(f"Layout scan ({elapsed:.1f}s): {page_count} pages, {unique_imgs} unique images mapped.")
    return (smask_map, smask_parents, max_render_in, xref_pages, xref_dims)


def apply_smask_update(doc, smask_out, new_w, new_h):
    """Write a pre-compressed SMask back to the PDF on the main PyMuPDF thread."""
    if not smask_out:
        return
    smask_xref, comp_bytes = smask_out
    try:
        doc.update_stream(smask_xref, comp_bytes, compress=False)
        doc.xref_set_key(smask_xref, "Width", str(new_w))
        doc.xref_set_key(smask_xref, "Height", str(new_h))
        doc.xref_set_key(smask_xref, "BitsPerComponent", "8")
        doc.xref_set_key(smask_xref, "ColorSpace", "/DeviceGray")
        doc.xref_set_key(smask_xref, "Filter", "/FlateDecode")
        doc.xref_set_key(smask_xref, "DecodeParms", "null")
        doc.xref_set_key(smask_xref, "Decode", "null")
    except Exception:
        pass


def optimize_web_images(doc, image_usage, executor, tmpdir, reporter, prog_start, prog_end):
    """Pass 1: Full-parallel decode + CMYK->sRGB + downsample + MozJPEG 4.0.3."""
    t0 = time.perf_counter()
    reporter.set_step(f"Pass 1/4: Optimizing images for web ({MAX_WORKERS} workers, MozJPEG 4.0.3)...")
    smask_map, smask_parents, max_render_in, _, _ = image_usage
    smask_xrefs = set(smask_parents.keys())

    tasks = []
    for xref, (max_w_in, max_h_in) in max_render_in.items():
        if xref in smask_xrefs:
            continue
        smask_xref = smask_map.get(xref, 0)
        smask_unshared = smask_xref > 0 and len(smask_parents.get(smask_xref, ())) == 1
        tasks.append((
            xref,
            max_w_in,
            max_h_in,
            smask_xref,
            smask_unshared,
            WEB_DPI_THRESHOLD,
            WEB_TARGET_DPI,
            WEB_JPEG_QUALITY,
            MIN_IMAGE_PIXELS,
            tmpdir,
        ))

    if not tasks:
        reporter.set_progress(prog_end)
        return

    pending = {executor.submit(_worker_process_web_image, t): t[0] for t in tasks}
    total = len(pending)
    completed = 0
    optimized_count = 0
    downsampled_count = 0
    skipped_count = 0

    while pending:
        reporter.check_cancelled()
        done, _ = concurrent.futures.wait(
            pending.keys(),
            timeout=0.2,
            return_when=concurrent.futures.FIRST_COMPLETED,
        )
        for fut in done:
            xref = pending.pop(fut)
            completed += 1
            reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
            try:
                _, status, payload = fut.result()
                if status == "ok":
                    jpeg_bytes, new_w, new_h, pdf_cs, was_downsampled, smask_out = payload
                    doc.update_stream(xref, jpeg_bytes, compress=False)
                    doc.xref_set_key(xref, "Width", str(new_w))
                    doc.xref_set_key(xref, "Height", str(new_h))
                    doc.xref_set_key(xref, "BitsPerComponent", "8")
                    doc.xref_set_key(xref, "ColorSpace", pdf_cs)
                    doc.xref_set_key(xref, "Filter", "/DCTDecode")
                    doc.xref_set_key(xref, "DecodeParms", "null")
                    doc.xref_set_key(xref, "Decode", "null")
                    doc.xref_set_key(xref, "Intent", "null")
                    apply_smask_update(doc, smask_out, new_w, new_h)
                    optimized_count += 1
                    if was_downsampled:
                        downsampled_count += 1
                else:
                    skipped_count += 1
            except Exception as exc:
                reporter.log(f"Skipped web image xref {xref}: {exc}", level="warn")
                skipped_count += 1

    elapsed = time.perf_counter() - t0
    reporter.log(
        f"Web images ({elapsed:.1f}s): {optimized_count} re-encoded "
        f"({downsampled_count} downsampled to {WEB_TARGET_DPI} PPI), {skipped_count} kept as-is."
    )


def optimize_print_images(doc, image_usage, executor, reporter, prog_start, prog_end):
    """Pass 2: Full-parallel print-safe 300 PPI cap. Returns dict of updated (w, h) per xref."""
    updated_dims = {}
    if not PRINT_CAP_OVERSIZED_DPI:
        reporter.set_progress(prog_end)
        return updated_dims

    t0 = time.perf_counter()
    reporter.set_step(f"Pass 2/4: Checking print images for >{PRINT_DPI_THRESHOLD} PPI ({MAX_WORKERS} workers)...")
    smask_map, smask_parents, max_render_in, _, _ = image_usage
    smask_xrefs = set(smask_parents.keys())

    tasks = []
    for xref, (max_w_in, max_h_in) in max_render_in.items():
        if xref in smask_xrefs:
            continue
        smask_xref = smask_map.get(xref, 0)
        smask_unshared = smask_xref > 0 and len(smask_parents.get(smask_xref, ())) == 1
        tasks.append((
            xref,
            max_w_in,
            max_h_in,
            smask_xref,
            smask_unshared,
            PRINT_DPI_THRESHOLD,
            PRINT_TARGET_DPI,
            PRINT_RGB_JPEG_QUALITY,
            MIN_IMAGE_PIXELS,
        ))

    if not tasks:
        reporter.set_progress(prog_end)
        return updated_dims

    pending = {executor.submit(_worker_process_print_image, t): t[0] for t in tasks}
    total = len(pending)
    completed = 0
    downsampled_count = 0
    kept_cmyk_jpeg_count = 0

    while pending:
        reporter.check_cancelled()
        done, _ = concurrent.futures.wait(
            pending.keys(),
            timeout=0.2,
            return_when=concurrent.futures.FIRST_COMPLETED,
        )
        for fut in done:
            xref = pending.pop(fut)
            completed += 1
            reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
            try:
                _, status, payload = fut.result()
                if status == "ok":
                    new_bytes, filter_name, new_w, new_h, smask_out = payload
                    doc.update_stream(xref, new_bytes, compress=False)
                    doc.xref_set_key(xref, "Width", str(new_w))
                    doc.xref_set_key(xref, "Height", str(new_h))
                    doc.xref_set_key(xref, "BitsPerComponent", "8")
                    doc.xref_set_key(xref, "Filter", filter_name)
                    doc.xref_set_key(xref, "DecodeParms", "null")
                    doc.xref_set_key(xref, "Decode", "null")
                    apply_smask_update(doc, smask_out, new_w, new_h)
                    updated_dims[xref] = (new_w, new_h)
                    downsampled_count += 1
                elif status == "kept_cmyk":
                    kept_cmyk_jpeg_count += 1
            except Exception as exc:
                reporter.log(f"Skipped print image xref {xref}: {exc}", level="warn")

    elapsed = time.perf_counter() - t0
    if downsampled_count:
        reporter.log(f"Print images ({elapsed:.1f}s): {downsampled_count} oversized image(s) capped to {PRINT_TARGET_DPI} PPI.")
    else:
        reporter.log(f"Print images ({elapsed:.1f}s): All images within {PRINT_TARGET_DPI} PPI print target (or kept lossless).")
    if kept_cmyk_jpeg_count:
        reporter.log(
            f"Note: {kept_cmyk_jpeg_count} high-PPI CMYK JPEG(s) were left untouched to avoid RIP color-inversion "
            f"or file bloat. Cap 'Maximum Image Resolution: 300 dpi' in Scribus export to shrink those at source.",
            level="warn",
        )
    return updated_dims


def is_rgb_colorspace(doc, xref, cs_name):
    """Detect 3-channel RGB color spaces from PDF metadata without decoding image pixels."""
    if cs_name in ("DeviceRGB", "CalRGB"):
        return True
    if cs_name in ("DeviceCMYK", "DeviceGray", "CalGray"):
        return False

    cs_type, cs_val = doc.xref_get_key(xref, "ColorSpace")
    if cs_type == "xref":
        m = re.match(r"(\d+)", cs_val)
        if m:
            cs_val = doc.xref_object(int(m.group(1)), compressed=True)

    if "/DeviceRGB" in cs_val or "/CalRGB" in cs_val:
        return True
    if "/ICCBased" in cs_val:
        m = re.search(r"(\d+)\s+0\s+R", cs_val)
        if m and doc.xref_get_key(int(m.group(1)), "N")[1] == "3":
            return True
    return False


def collect_print_preflight_warnings(doc, image_usage, updated_dims):
    """Fast metadata-only print preflight audit reusing the already-computed parallel layout map."""
    warnings = []
    page_count = len(doc)

    if page_count % 2 != 0:
        warnings.append(f"Odd page count ({page_count} pages) — print bindings require an even number of pages.")
    elif page_count % 4 != 0:
        warnings.append(f"Page count ({page_count}) is not a multiple of 4 (fine for perfect-bound, check if saddle-stitched).")

    page_sizes = set()
    unembedded_fonts = set()
    for page in doc:
        page_sizes.add((round(page.rect.width, 1), round(page.rect.height, 1)))
        for f in page.get_fonts(full=True):
            ext, ftype, basefont = f[1], f[2], f[3]
            if ext == "n/a" and ftype != "Type3":
                unembedded_fonts.add(basefont or f[4] or f"xref {f[0]}")

    if len(page_sizes) > 1:
        dims_str = ", ".join(f"{w/72:.2f}x{h/72:.2f}\"" for w, h in sorted(page_sizes))
        warnings.append(f"Inconsistent page dimensions detected: {dims_str}.")

    if unembedded_fonts:
        warnings.append(f"Unembedded font(s) found: {', '.join(sorted(unembedded_fonts))}.")

    cat_xref = doc.pdf_catalog()
    if doc.xref_get_key(cat_xref, "OutputIntents")[0] == "null":
        warnings.append("No PDF /OutputIntents color profile found (export as PDF/X-1a, PDF/X-3, or PDF/X-4 if your printer requires one).")

    spot_names = set()
    for xref in range(1, doc.xref_length()):
        obj = doc.xref_object(xref, compressed=True)
        if "/Separation" in obj:
            for m in re.finditer(r"/Separation\s*/([^\s/\[\]<>()]+)", obj):
                name = m.group(1)
                if name not in ("All", "None"):
                    spot_names.add(name)
        elif "/DeviceN" in obj:
            spot_names.add("DeviceN")
    if spot_names:
        warnings.append(f"Spot/Pantone color space(s) detected: {', '.join(sorted(spot_names))} (digital CMYK presses may shift or reject these).")

    _, smask_parents, max_render_in, xref_pages, xref_dims = image_usage
    smask_xrefs = set(smask_parents.keys())
    low_res_hits = []
    rgb_count = 0

    for xref, (max_w_in, max_h_in) in max_render_in.items():
        if xref in smask_xrefs:
            continue
        try:
            if doc.xref_get_key(xref, "ImageMask")[1].lower() == "true":
                continue
            dims = xref_dims.get(xref)
            if not dims:
                continue
            w, h, bpc, cs_name = dims
            if xref in updated_dims:
                w, h = updated_dims[xref]
            if bpc == 1 or (w < MIN_IMAGE_PIXELS and h < MIN_IMAGE_PIXELS):
                continue

            if is_rgb_colorspace(doc, xref, cs_name):
                rgb_count += 1

            eff_dpi = min(w / max_w_in, h / max_h_in)
            if eff_dpi < PRINT_MIN_DPI_WARN:
                pages_str = ",".join(str(p) for p in sorted(xref_pages.get(xref, ())))
                low_res_hits.append(f"p.{pages_str} ({int(round(eff_dpi))} PPI)")
        except Exception:
            pass

    if low_res_hits:
        sample = ", ".join(low_res_hits[:8])
        extra = f" (+{len(low_res_hits) - 8} more)" if len(low_res_hits) > 8 else ""
        warnings.append(f"Low-resolution image(s) below {PRINT_MIN_DPI_WARN} PPI: {sample}{extra}.")

    if WARN_ON_RGB_IN_PRINT and rgb_count > 0:
        warnings.append(f"{rgb_count} RGB image(s) detected in print PDF (OK for digital presses that accept RGB, verify if CMYK-only is required).")

    return warnings


def linearize_pdf(pdf_path, reporter):
    """Apply Fast Web View linearization via qpdf (runs entirely in local RAM/temp)."""
    qpdf = shutil.which("qpdf")
    if not qpdf:
        raise RuntimeError(
            "'qpdf' is required for Fast Web View linearization. "
            "Install it with: sudo apt install qpdf"
        )

    tmp_linear = f"{pdf_path}.linear.tmp"
    try:
        res = subprocess.run(
            [qpdf, "--linearize", pdf_path, tmp_linear],
            capture_output=True,
            text=True,
            **subprocess_extra_kwargs(),
        )
        if res.returncode not in (0, 3) or not os.path.isfile(tmp_linear):
            raise RuntimeError(f"qpdf linearization failed (exit {res.returncode}): {res.stderr.strip()}")
        os.replace(tmp_linear, pdf_path)
        reporter.log("Linearized web PDF for Fast Web View (qpdf).")
    finally:
        if os.path.exists(tmp_linear):
            os.remove(tmp_linear)


def clean_match(text, is_email=False):
    text = text.rstrip(".,;:!) \n\r")
    if not text:
        return ""

    parts = text.split("\n")
    valid_text = parts[0]

    for part in parts[1:]:
        part_clean = part.strip()
        if not part_clean:
            break

        if is_email:
            if valid_text.endswith("@") or valid_text.endswith("."):
                valid_text += "\n" + part
            elif part.startswith("@") or part.startswith("."):
                valid_text += "\n" + part
            else:
                break
        else:
            if valid_text.endswith("\xad") or valid_text.endswith("\u00ad") or valid_text.endswith("-"):
                valid_text += "\n" + part
            elif part.startswith("/"):
                valid_text += "\n" + part
            elif re.search(r"[0-9/=_?&+\-]", part_clean):
                valid_text += "\n" + part
            else:
                break

    return valid_text.rstrip(".,;:!) \n\r")


def pass1_online(input_pdf, output_pdf, output_label, image_usage, executor, tmpdir, reporter):
    t0 = time.perf_counter()
    reporter.set_step("Pass 1/4: Injecting hyperlinks...")
    reporter.set_progress(12)

    # Exclude image extraction so rawdict only parses text characters
    text_flags = getattr(fitz, "TEXTFLAGS_RAWDICT", fitz.TEXTFLAGS_DICT) & ~fitz.TEXT_PRESERVE_IMAGES

    doc = fitz.open(input_pdf)
    try:
        links_added = 0
        page_count = max(len(doc), 1)

        PUNC_CLASS = r"[/.\-=_?&@+\xad\u00ad]"
        SAFE_NL = rf"(?:(?<={PUNC_CLASS})\n|\n(?={PUNC_CLASS}))"
        URL_CHARS = r"[a-zA-Z0-9./?=_%:\-@+&\xad\u00ad]"

        EMAIL_CHARS = r"[a-zA-Z0-9._%+\-\xad\u00ad]"
        EMAIL_PUNC = r"[.\-_\xad\u00ad@]"
        EMAIL_SAFE_NL = rf"(?:(?<={EMAIL_PUNC})\n|\n(?={EMAIL_PUNC}))"

        email_regex = re.compile(
            rf"(?<![a-zA-Z0-9._%+\-])(?:{EMAIL_CHARS}|{EMAIL_SAFE_NL})+@(?:{EMAIL_CHARS}|{EMAIL_SAFE_NL})+\.[a-zA-Z\xad\u00ad]{{2,}}",
            re.IGNORECASE,
        )

        p1 = rf"(?:https?://\n?|www\.\n?)(?:{URL_CHARS}|{SAFE_NL})+"
        p2 = rf"\b[a-zA-Z0-9.\-\xad\u00ad]+\.(?:com|org|net|edu|gov|io|co|us|uk|ca)(?:/(?:{URL_CHARS}|{SAFE_NL})*)?"
        url_regex = re.compile(f"({p1}|{p2})", re.IGNORECASE)

        for page_idx, page in enumerate(doc, start=1):
            reporter.check_cancelled()
            reporter.set_progress(12 + 8 * (page_idx / page_count))

            full_text = ""
            char_bboxes = []

            data = page.get_text("rawdict", flags=text_flags)
            for block in data.get("blocks", []):
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    prev_rect = None
                    for span in line.get("spans", []):
                        space_thresh = span.get("size", 10) * 0.20

                        for char in span.get("chars", []):
                            c = char["c"]
                            r = fitz.Rect(char["bbox"])

                            if c == " ":
                                full_text += " "
                                char_bboxes.append(r)
                                prev_rect = r
                                continue

                            if prev_rect and (r.x0 - prev_rect.x1) > space_thresh:
                                full_text += " "
                                char_bboxes.append(None)

                            full_text += c
                            char_bboxes.append(r)
                            prev_rect = r

                    full_text += "\n"
                    char_bboxes.append(None)
                full_text += "\n"
                char_bboxes.append(None)

            used_indices = set()

            def process_matches(pattern, is_email):
                nonlocal links_added
                for match in pattern.finditer(full_text):
                    start, end = match.span()

                    if any(i in used_indices for i in range(start, end)):
                        continue

                    valid_text = clean_match(match.group(0), is_email)
                    if not valid_text:
                        continue

                    actual_len = len(valid_text)
                    used_indices.update(range(start, start + actual_len))

                    link_rects = [
                        char_bboxes[i]
                        for i in range(start, start + actual_len)
                        if i < len(char_bboxes) and char_bboxes[i]
                    ]
                    if not link_rects:
                        continue

                    link_rects.sort(key=lambda r: (round(r.y0, 1), r.x0))
                    merged_rects = []
                    current_rect = fitz.Rect(link_rects[0])

                    for r in link_rects[1:]:
                        if abs(current_rect.y0 - r.y0) < 5 and abs(current_rect.y1 - r.y1) < 5:
                            current_rect |= r
                        else:
                            merged_rects.append(current_rect)
                            current_rect = fitz.Rect(r)
                    merged_rects.append(current_rect)

                    clean_uri = valid_text.replace("\n", "").replace("\xad", "-").replace("\u00ad", "-")
                    clean_uri = clean_uri.replace("--", "-")

                    if is_email:
                        final_uri = f"mailto:{clean_uri}"
                    else:
                        final_uri = clean_uri if clean_uri.startswith("http") else "https://" + clean_uri

                    for mr in merged_rects:
                        page.insert_link({"kind": fitz.LINK_URI, "from": mr, "uri": final_uri})
                        if DEBUG_MODE:
                            page.draw_rect(mr, color=(1, 0, 0), width=0.5)

                    links_added += 1

            process_matches(email_regex, is_email=True)
            process_matches(url_regex, is_email=False)

        optimize_web_images(doc, image_usage, executor, tmpdir, reporter, prog_start=20, prog_end=38)

        reporter.check_cancelled()
        reporter.set_step("Pass 1/4: Saving & linearizing web PDF...")
        doc.save(output_pdf, garbage=4, deflate=True, clean=True)
    finally:
        doc.close()

    linearize_pdf(output_pdf, reporter)
    reporter.set_progress(44)

    orig_mb = os.path.getsize(input_pdf) / (1024 * 1024)
    out_mb = os.path.getsize(output_pdf) / (1024 * 1024)
    saved_pct = (1.0 - (out_mb / orig_mb)) * 100 if orig_mb > 0 else 0.0
    elapsed = time.perf_counter() - t0

    reporter.log(
        f"Pass 1 Complete ({elapsed:.1f}s) -> {output_label} ({links_added} links | {orig_mb:.2f} MB -> {out_mb:.2f} MB, {saved_pct:.1f}% smaller)",
        level="success",
    )
    if DEBUG_MODE:
        reporter.log(f"DEBUG MODE ON: Red link boxes drawn in {output_label}", level="warn")


def pass2_print(input_pdf, output_pdf, output_label, image_usage, executor, reporter):
    t0 = time.perf_counter()
    reporter.set_step("Pass 2/4: Preparing clean print-optimized PDF...")
    reporter.set_progress(46)

    doc = fitz.open(input_pdf)
    try:
        for page in doc:
            reporter.check_cancelled()
            for link in list(page.get_links()):
                page.delete_link(link)
            for annot in list(page.annots() or []):
                page.delete_annot(annot)
            for widget in list(page.widgets() or []):
                page.delete_widget(widget)

        updated_dims = optimize_print_images(doc, image_usage, executor, reporter, prog_start=48, prog_end=60)

        reporter.check_cancelled()
        reporter.set_step("Pass 2/4: Running print preflight checks...")
        warnings = collect_print_preflight_warnings(doc, image_usage, updated_dims)

        reporter.check_cancelled()
        reporter.set_step("Pass 2/4: Saving print-optimized PDF...")
        doc.save(output_pdf, garbage=4, deflate=True)
    finally:
        doc.close()

    out_mb = os.path.getsize(output_pdf) / (1024 * 1024)
    if out_mb > PRINT_MAX_SIZE_MB:
        warnings.insert(0, f"File size is {out_mb:.1f} MB (exceeds {PRINT_MAX_SIZE_MB} MB upload cap).")

    if warnings:
        reporter.log("Print Preflight Warnings:", level="warn")
        for w in warnings:
            reporter.log(f"  - {w}", level="warn")
    else:
        reporter.log("Print Preflight Passed: No issues detected.", level="success")

    reporter.set_progress(66)
    elapsed = time.perf_counter() - t0
    reporter.log(f"Pass 2 Complete ({elapsed:.1f}s) -> {output_label} ({out_mb:.2f} MB)", level="success")


def pass3_ondemand(print_pdf, output_pdf, output_label, reporter):
    """Build shrunk/shimmied print PDF from Pass 2 so /OutputIntents & optimizations carry over."""
    t0 = time.perf_counter()
    reporter.set_step(f"Pass 3/4: Scaling & shimming {ONDEMAND_SUFFIX} PDF...")
    reporter.set_progress(68)

    src_doc = fitz.open(print_pdf)
    dest_doc = fitz.open(print_pdf)
    try:
        orig_count = len(src_doc)
        scale_factor = 0.98

        for i in range(orig_count):
            reporter.check_cancelled()
            reporter.set_progress(68 + 13 * ((i + 1) / max(orig_count, 1)))

            src_page = src_doc[i]
            w, h = src_page.rect.width, src_page.rect.height

            scaled_w = w * scale_factor
            scaled_h = h * scale_factor

            y0 = (h - scaled_h) / 2
            y1 = y0 + scaled_h

            is_odd = (i + 1) % 2 != 0
            if is_odd:
                x0, x1 = 0, scaled_w
            else:
                x0, x1 = w - scaled_w, w

            new_page = dest_doc.new_page(width=w, height=h)
            new_page.show_pdf_page(fitz.Rect(x0, y0, x1, y1), src_doc, i)

            if ONDEMAND_TRIM_INSET_IN:
                top_in, bot_in, out_in, in_in = ONDEMAND_TRIM_INSET_IN
                left_pt = (in_in if is_odd else out_in) * 72.0
                right_pt = w - ((out_in if is_odd else in_in) * 72.0)
                new_page.set_trimbox(fitz.Rect(left_pt, top_in * 72.0, right_pt, h - bot_in * 72.0))
            else:
                if src_page.trimbox != src_page.mediabox:
                    new_page.set_trimbox(src_page.trimbox)
                if src_page.bleedbox != src_page.mediabox:
                    new_page.set_bleedbox(src_page.bleedbox)

        if orig_count > 0:
            dest_doc.delete_pages(from_page=0, to_page=orig_count - 1)

        reporter.check_cancelled()
        reporter.set_step(f"Pass 3/4: Saving {ONDEMAND_SUFFIX} PDF...")
        dest_doc.save(output_pdf, garbage=4, deflate=True)
    finally:
        src_doc.close()
        dest_doc.close()

    reporter.set_progress(84)
    out_mb = os.path.getsize(output_pdf) / (1024 * 1024)
    elapsed = time.perf_counter() - t0
    reporter.log(f"Pass 3 Complete ({elapsed:.1f}s) -> {output_label} ({out_mb:.2f} MB)", level="success")


def pass4_covers(input_pdf, base_name, executor, tmpdir, reporter):
    """Export Page 1 as MozJPEG + whichever of AVIF or WebP is smaller, encoded in parallel."""
    t0 = time.perf_counter()
    reporter.set_step("Pass 4/4: Rendering & encoding cover images in parallel...")
    reporter.set_progress(85)

    doc = fitz.open(input_pdf)
    try:
        if len(doc) == 0:
            raise RuntimeError("Source PDF has 0 pages; cannot export cover.")
        page = doc[0]
        clip = page.trimbox if COVER_USE_TRIMBOX else None
        pix = page.get_pixmap(dpi=COVER_DPI, colorspace=fitz.csRGB, alpha=False, clip=clip)
        w, h, rgb_bytes = pix.width, pix.height, pix.samples
        pix = None
    finally:
        doc.close()

    tasks = [
        ("jpg", w, h, rgb_bytes, COVER_JPEG_QUALITY, COVER_JPEG_SUBSAMPLING, COVER_AVIF_SPEED, tmpdir),
        ("webp", w, h, rgb_bytes, COVER_WEBP_QUALITY, "4:2:0", COVER_AVIF_SPEED, tmpdir),
        ("avif", w, h, rgb_bytes, COVER_AVIF_QUALITY, COVER_AVIF_SUBSAMPLING, COVER_AVIF_SPEED, tmpdir),
    ]

    pending = {executor.submit(_worker_encode_cover, t) for t in tasks}
    results = {}
    done_count = 0

    while pending:
        reporter.check_cancelled()
        done, pending = concurrent.futures.wait(
            pending,
            timeout=0.2,
            return_when=concurrent.futures.FIRST_COMPLETED,
        )
        for fut in done:
            fmt, data = fut.result()
            results[fmt] = data
            done_count += 1
            reporter.set_progress(85 + 9 * (done_count / len(tasks)))

    jpg_name = f"{base_name}-{COVER_SUFFIX}.jpg"
    avif_name = f"{base_name}-{COVER_SUFFIX}.avif"
    webp_name = f"{base_name}-{COVER_SUFFIX}.webp"

    jpg_local = os.path.join(tmpdir, jpg_name)
    with open(jpg_local, "wb") as f:
        f.write(results["jpg"])

    avif_bytes = results["avif"]
    webp_bytes = results["webp"]

    if len(avif_bytes) <= len(webp_bytes):
        winner_name, winner_bytes, winner_label = avif_name, avif_bytes, "AVIF"
        loser_name, loser_kb, loser_label = webp_name, len(webp_bytes) / 1024, "WebP"
    else:
        winner_name, winner_bytes, winner_label = webp_name, webp_bytes, "WebP"
        loser_name, loser_kb, loser_label = avif_name, len(avif_bytes) / 1024, "AVIF"

    winner_local = os.path.join(tmpdir, winner_name)
    with open(winner_local, "wb") as f:
        f.write(winner_bytes)

    jpg_kb = len(results["jpg"]) / 1024
    winner_kb = len(winner_bytes) / 1024
    elapsed = time.perf_counter() - t0
    reporter.log(
        f"Pass 4 Complete ({elapsed:.1f}s, {w}x{h}px) -> {jpg_name} ({jpg_kb:.0f} KB) & "
        f"{winner_name} ({winner_kb:.0f} KB; {winner_label} beat {loser_label} at {loser_kb:.0f} KB)",
        level="success",
    )
    return (jpg_local, jpg_name, winner_local, winner_name, loser_name)


def run_pipeline(reporter):
    if MISSING_DEPS:
        raise RuntimeError(
            f"Missing required Python package(s): {', '.join(MISSING_DEPS)}\n"
            "Install on Debian/Ubuntu with:\n"
            "sudo apt update && sudo apt install -y python3-pip python3-tk qpdf && "
            'pip3 install --break-system-packages --upgrade pymupdf "pillow>=11.3" jpeglib'
        )

    missing_codecs = [fmt for fmt in ("AVIF", "WEBP") if fmt not in Image.SAVE]
    if missing_codecs:
        raise RuntimeError(
            f"Your installed Pillow lacks {', '.join(missing_codecs)} write support.\n"
            'Upgrade Pillow with: pip3 install --break-system-packages --upgrade "pillow>=11.3"'
        )

    work_folder = os.path.dirname(os.path.abspath(__file__))
    os.chdir(work_folder)

    skip_tokens = (ONLINE_SUFFIX, PRINT_SUFFIX, ONDEMAND_SUFFIX)
    pdf_files = [
        f for f in os.listdir(".")
        if f.endswith(".pdf") and not any(tok in f for tok in skip_tokens)
    ]

    if not pdf_files:
        raise RuntimeError("No source PDF found in this folder. Place your single source PDF next to PyDFAL.py.")

    if len(pdf_files) > 1:
        raise RuntimeError(
            "Multiple source PDFs found in this folder:\n  - "
            + "\n  - ".join(sorted(pdf_files))
            + "\nKeep only one source PDF here to avoid mix-ups."
        )

    input_file = pdf_files[0]
    base_name = os.path.splitext(input_file)[0]

    online_name = f"{base_name}-{ONLINE_SUFFIX}.pdf"
    print_name = f"{base_name}-{PRINT_SUFFIX}.pdf"
    ondemand_name = f"{base_name}-{ONDEMAND_SUFFIX}.pdf"

    reporter.set_file(input_file)
    t_start = time.perf_counter()

    # Stage source PDF locally so SMB/network latency never stalls workers or saves
    tmpdir, storage_label = create_local_workspace(input_file)
    local_source = os.path.join(tmpdir, "source.pdf")
    local_online = os.path.join(tmpdir, online_name)
    local_print = os.path.join(tmpdir, print_name)
    local_ondemand = os.path.join(tmpdir, ondemand_name)

    executor = None
    cancelled = False

    try:
        reporter.set_step(f"Staging source PDF to {storage_label}...")
        reporter.set_progress(1)
        shutil.copyfile(input_file, local_source)

        with fitz.open(local_source) as probe:
            page_count = len(probe)

        # Spawn isolated workers pointing at the fast local RAM/temp copy
        mp_ctx = multiprocessing.get_context("spawn")
        executor = concurrent.futures.ProcessPoolExecutor(
            max_workers=MAX_WORKERS,
            mp_context=mp_ctx,
            initializer=_init_worker,
            initargs=(local_source,),
        )

        # Single parallel layout scan reused across Pass 1, Pass 2, and Preflight
        image_usage = collect_image_usage_parallel(
            page_count, executor, reporter, prog_start=2, prog_end=12
        )

        pass1_online(local_source, local_online, online_name, image_usage, executor, tmpdir, reporter)
        pass2_print(local_source, local_print, print_name, image_usage, executor, reporter)
        pass3_ondemand(local_print, local_ondemand, ondemand_name, reporter)
        jpg_local, jpg_name, winner_local, winner_name, loser_name = pass4_covers(
            local_source, base_name, executor, tmpdir, reporter
        )

        # Copy finished artifacts back to destination folder (copyfile avoids CIFS chmod issues)
        reporter.check_cancelled()
        reporter.set_step("Copying finished files back to folder...")
        deliverables = [
            (local_online, online_name),
            (local_print, print_name),
            (local_ondemand, ondemand_name),
            (jpg_local, jpg_name),
            (winner_local, winner_name),
        ]
        for idx, (src_p, dst_name) in enumerate(deliverables, start=1):
            reporter.check_cancelled()
            shutil.copyfile(src_p, os.path.join(work_folder, dst_name))
            reporter.set_progress(94 + 6 * (idx / len(deliverables)))

        stale_loser = os.path.join(work_folder, loser_name)
        if os.path.exists(stale_loser):
            try:
                os.remove(stale_loser)
            except OSError:
                pass

        total_elapsed = time.perf_counter() - t_start
        reporter.set_step(f"Finished in {total_elapsed:.1f}s! 3 PDFs + 2 Cover images generated.")
        reporter.log(f"All processes finished successfully in {total_elapsed:.1f}s!", level="success")
    except CancelledError:
        cancelled = True
        raise
    finally:
        if executor is not None:
            executor.shutdown(wait=not cancelled, cancel_futures=True)
            if cancelled and getattr(executor, "_processes", None):
                for proc in list(executor._processes.values()):
                    try:
                        proc.terminate()
                    except Exception:
                        pass
        shutil.rmtree(tmpdir, ignore_errors=True)


def launch_gui():
    import tkinter as tk
    from tkinter import ttk
    from tkinter.scrolledtext import ScrolledText

    root = tk.Tk()
    root.title("PyDFAL — PDF Processor")
    root.geometry("680x450")
    root.minsize(540, 350)

    msg_queue = queue.Queue()
    cancel_event = threading.Event()
    closed = {"value": False}

    frame = ttk.Frame(root, padding=14)
    frame.pack(fill="both", expand=True)

    file_var = tk.StringVar(value="Scanning folder for source PDF...")
    step_var = tk.StringVar(value="Starting...")

    ttk.Label(frame, text="File:", font=("TkDefaultFont", 10, "bold")).grid(row=0, column=0, sticky="w")
    ttk.Label(frame, textvariable=file_var, font=("TkDefaultFont", 10)).grid(row=0, column=1, sticky="w", padx=(8, 0))

    ttk.Label(frame, textvariable=step_var).grid(row=1, column=0, columnspan=2, sticky="w", pady=(10, 4))

    progress = ttk.Progressbar(frame, mode="determinate", maximum=100)
    progress.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 10))

    log_box = ScrolledText(frame, height=15, wrap="word", state="disabled")
    log_box.grid(row=3, column=0, columnspan=2, sticky="nsew")
    log_box.tag_config("info", foreground="#222222")
    log_box.tag_config("success", foreground="#1b7a2f")
    log_box.tag_config("warn", foreground="#b35c00")
    log_box.tag_config("error", foreground="#c62828")

    def on_exit():
        closed["value"] = True
        cancel_event.set()
        try:
            root.destroy()
        except tk.TclError:
            pass

    btn_row = ttk.Frame(frame)
    btn_row.grid(row=4, column=0, columnspan=2, sticky="e", pady=(10, 0))
    ttk.Button(btn_row, text="Exit", command=on_exit, width=12).pack()

    frame.columnconfigure(1, weight=1)
    frame.rowconfigure(3, weight=1)
    root.protocol("WM_DELETE_WINDOW", on_exit)

    def append_log(text, level="info"):
        log_box.configure(state="normal")
        log_box.insert("end", text + "\n", level)
        log_box.see("end")
        log_box.configure(state="disabled")

    def worker():
        reporter = Reporter(msg_queue=msg_queue, cancel_event=cancel_event)
        try:
            run_pipeline(reporter)
        except CancelledError:
            pass
        except Exception as exc:
            msg_queue.put(("step", "Error — processing stopped."))
            msg_queue.put(("log", f"ERROR: {exc}", "error"))

    def poll_queue():
        if closed["value"]:
            return
        try:
            while True:
                item = msg_queue.get_nowait()
                kind = item[0]
                if kind == "file":
                    file_var.set(item[1])
                elif kind == "step":
                    step_var.set(item[1])
                elif kind == "progress":
                    progress["value"] = item[1]
                elif kind == "log":
                    append_log(item[1], item[2])
        except queue.Empty:
            pass

        if not closed["value"]:
            root.after(50, poll_queue)

    threading.Thread(target=worker, daemon=True).start()
    root.after(50, poll_queue)
    root.mainloop()


def should_use_gui():
    if "--gui" in sys.argv:
        return True
    if "--cli" in sys.argv:
        return False

    is_tty = sys.stdin.isatty() or sys.stdout.isatty()
    if is_tty:
        return False

    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def main():
    if should_use_gui():
        try:
            launch_gui()
            return
        except Exception as exc:
            print(f"GUI unavailable ({exc}); falling back to CLI mode.", file=sys.stderr)

    reporter = Reporter()
    try:
        run_pipeline(reporter)
    except Exception as exc:
        reporter.log(str(exc), level="error")
        sys.exit(1)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
