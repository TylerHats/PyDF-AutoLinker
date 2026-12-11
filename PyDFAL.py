#!/usr/bin/env python3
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

# Pass 4: Cover Image Export (Page 1) — tuned for matched minimal-loss visual quality
COVER_DPI = 200                 # 200 DPI = 1700x2200 on 8.5x11 (set 300 for 2550x3300)
COVER_USE_TRIMBOX = False       # Set True to crop cover to PDF TrimBox (removes print bleed)
COVER_JPEG_QUALITY = 92         # MozJPEG 4:4:4
COVER_WEBP_QUALITY = 90         # WebP (method=6)
COVER_AVIF_QUALITY = 82         # AVIF 4:4:4 (perceptually matched to WebP q=90 / MozJPEG q=92)
COVER_AVIF_SPEED = 4            # 0=slowest/smallest, 10=fastest; 4 is the sweet spot for single covers

MIN_IMAGE_PIXELS = 64           # Skip tiny icons/sprites smaller than this on both axes

# Check third-party dependencies gracefully so GUI launches can display missing-package errors
MISSING_DEPS = []
try:
    import fitz  # PyMuPDF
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


def _resize_smask_flate(smask_info, new_w, new_h):
    """Resize and zlib-compress an unshared 8-bit grayscale SMask inside a worker process."""
    if not smask_info:
        return None
    smask_xref, m_w, m_h, m_samples = smask_info
    if (m_w, m_h) == (new_w, new_h):
        return None
    m_img = Image.frombytes("L", (m_w, m_h), m_samples)
    m_img = m_img.resize((new_w, new_h), LANCZOS)
    return (smask_xref, zlib.compress(m_img.tobytes()))


def _worker_encode_web_image(task):
    """CPU-bound Pass 1 worker: Lanczos resize + MozJPEG 4.0.3 encode + optional SMask resize."""
    (
        xref,
        target_mode,
        pdf_cs,
        orig_w,
        orig_h,
        samples,
        new_w,
        new_h,
        was_downsampled,
        quality,
        orig_stream_len,
        needs_cs_cleanup,
        smask_info,
        tmpdir,
    ) = task

    pil_img = Image.frombytes(target_mode, (orig_w, orig_h), samples)
    if was_downsampled:
        pil_img = pil_img.resize((new_w, new_h), LANCZOS)

    tmp_jpg = os.path.join(tmpdir, f"web_{os.getpid()}.jpg")
    jpeg_bytes = encode_mozjpeg(pil_img, quality, tmp_jpg, subsampling="4:2:0")

    # Size guard inside worker avoids transferring unneeded bytes back over IPC
    if not needs_cs_cleanup and len(jpeg_bytes) >= orig_stream_len:
        return (xref, "skip", None)

    smask_out = _resize_smask_flate(smask_info, new_w, new_h) if was_downsampled else None
    return (xref, "ok", (jpeg_bytes, new_w, new_h, pdf_cs, was_downsampled, smask_out))


def _worker_encode_print_image(task):
    """CPU-bound Pass 2 worker: print-safe Lanczos resize + 4:4:4 JPEG or lossless CMYK Flate."""
    (
        xref,
        n_comp,
        orig_w,
        orig_h,
        samples,
        new_w,
        new_h,
        orig_stream_len,
        jpeg_quality,
        smask_info,
    ) = task

    if n_comp in (1, 3):
        mode = "L" if n_comp == 1 else "RGB"
        pil_img = Image.frombytes(mode, (orig_w, orig_h), samples)
        pil_img = pil_img.resize((new_w, new_h), LANCZOS)
        new_bytes = encode_print_baseline_jpeg(pil_img, jpeg_quality)
        if len(new_bytes) >= orig_stream_len:
            return (xref, "skip", None)
        smask_out = _resize_smask_flate(smask_info, new_w, new_h)
        return (xref, "ok", (new_bytes, "/DCTDecode", new_w, new_h, smask_out))

    if n_comp == 4:
        pil_img = Image.frombytes("CMYK", (orig_w, orig_h), samples)
        pil_img = pil_img.resize((new_w, new_h), LANCZOS)
        comp_bytes = zlib.compress(pil_img.tobytes())
        if len(comp_bytes) >= orig_stream_len:
            return (xref, "kept_cmyk", None)
        smask_out = _resize_smask_flate(smask_info, new_w, new_h)
        return (xref, "ok", (comp_bytes, "/FlateDecode", new_w, new_h, smask_out))

    return (xref, "skip", None)


def _worker_encode_cover(task):
    """CPU-bound Pass 4 worker: encode one cover format (jpg, webp, or avif)."""
    fmt, w, h, rgb_bytes, quality, avif_speed, tmpdir = task
    cover_img = Image.frombytes("RGB", (w, h), rgb_bytes)

    if fmt == "jpg":
        tmp_jpg = os.path.join(tmpdir, f"cover_{os.getpid()}.jpg")
        return ("jpg", encode_mozjpeg(cover_img, quality, tmp_jpg, subsampling="4:4:4"))

    buf = io.BytesIO()
    if fmt == "webp":
        cover_img.save(buf, format="WEBP", quality=quality, method=6)
        return ("webp", buf.getvalue())

    if fmt == "avif":
        cover_img.save(buf, format="AVIF", quality=quality, subsampling="4:4:4", speed=avif_speed)
        return ("avif", buf.getvalue())

    raise ValueError(f"Unsupported cover format: {fmt}")


def collect_image_usage(doc):
    """Scan all pages to map SMasks, page numbers, and largest rendered size per unique image xref."""
    smask_map = {}       # image_xref -> smask_xref
    smask_parents = {}   # smask_xref -> set of parent image_xrefs
    max_render_in = {}   # image_xref -> (max_width_inches, max_height_inches)
    xref_pages = {}      # image_xref -> set of 1-based page numbers

    for page_idx, page in enumerate(doc, start=1):
        for img in page.get_images(full=True):
            xref, smask = img[0], img[1]
            if xref <= 0:
                continue
            smask_map[xref] = smask
            if smask > 0:
                smask_parents.setdefault(smask, set()).add(xref)
            xref_pages.setdefault(xref, set()).add(page_idx)

        for info in page.get_image_info(xrefs=True):
            xref = info.get("xref", 0)
            if xref <= 0:
                continue
            xref_pages.setdefault(xref, set()).add(page_idx)
            t = info.get("transform")
            if t and len(t) >= 4:
                w_pt = math.hypot(t[0], t[1])
                h_pt = math.hypot(t[2], t[3])
            else:
                bbox = info.get("bbox", (0, 0, 0, 0))
                w_pt = abs(bbox[2] - bbox[0])
                h_pt = abs(bbox[3] - bbox[1])

            if w_pt <= 0 or h_pt <= 0:
                continue

            prev_w, prev_h = max_render_in.get(xref, (0.0, 0.0))
            max_render_in[xref] = (max(prev_w, w_pt / 72.0), max(prev_h, h_pt / 72.0))

    return smask_map, smask_parents, max_render_in, xref_pages


def extract_unshared_smask(doc, smask_xref, smask_parents):
    """Extract raw grayscale bytes for an unshared SMask on the main PyMuPDF thread."""
    if smask_xref <= 0 or len(smask_parents.get(smask_xref, ())) != 1:
        return None
    try:
        m_pix = fitz.Pixmap(doc, smask_xref)
        if m_pix.alpha:
            m_pix = fitz.Pixmap(m_pix, 0)
        if m_pix.colorspace != fitz.csGRAY:
            m_pix = fitz.Pixmap(fitz.csGRAY, m_pix)
        return (smask_xref, m_pix.width, m_pix.height, m_pix.samples)
    except Exception:
        return None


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


def optimize_web_images(doc, executor, tmpdir, reporter, prog_start, prog_end):
    """Pass 1: Parallel downsample + CMYK->sRGB + ICC strip + MozJPEG 4.0.3."""
    reporter.set_step(f"Pass 1/4: Optimizing images for web ({MAX_WORKERS} threads, MozJPEG 4.0.3)...")
    smask_map, smask_parents, max_render_in, _ = collect_image_usage(doc)
    smask_xrefs = set(smask_parents.keys())

    items = [(x, dims) for x, dims in max_render_in.items() if x not in smask_xrefs]
    if not items:
        reporter.set_progress(prog_end)
        return

    total = len(items)
    completed = 0
    optimized_count = 0
    downsampled_count = 0
    skipped_count = 0

    in_flight = {}  # future -> xref
    max_in_flight = max(MAX_WORKERS * 2, 4)

    def drain(wait_all=False):
        nonlocal completed, optimized_count, downsampled_count, skipped_count
        while in_flight:
            reporter.check_cancelled()
            done, _ = concurrent.futures.wait(
                in_flight.keys(),
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for fut in done:
                xref = in_flight.pop(fut)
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

            if not wait_all and len(in_flight) < max_in_flight:
                break

    for xref, (max_w_in, max_h_in) in items:
        reporter.check_cancelled()
        if len(in_flight) >= max_in_flight:
            drain(wait_all=False)

        try:
            if (
                doc.xref_get_key(xref, "ImageMask")[1].lower() == "true"
                or doc.xref_get_key(xref, "Mask")[0] != "null"
                or doc.xref_get_key(xref, "BitsPerComponent")[1] == "1"
            ):
                skipped_count += 1
                completed += 1
                reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
                continue

            smask_xref = smask_map.get(xref, 0)
            pix = fitz.Pixmap(doc, xref)
            orig_w, orig_h = pix.width, pix.height

            if orig_w < MIN_IMAGE_PIXELS and orig_h < MIN_IMAGE_PIXELS:
                skipped_count += 1
                completed += 1
                reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
                continue

            if (
                smask_xref > 0
                and pix.colorspace
                and pix.colorspace.n == 4
                and doc.xref_get_key(smask_xref, "Matte")[0] != "null"
            ):
                skipped_count += 1
                completed += 1
                reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
                continue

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

            samples = pix.samples
            pix = None

            eff_dpi = min(orig_w / max_w_in, orig_h / max_h_in)
            new_w, new_h = orig_w, orig_h
            was_downsampled = False

            if eff_dpi > WEB_DPI_THRESHOLD:
                scale = WEB_TARGET_DPI / eff_dpi
                new_w = max(1, round(orig_w * scale))
                new_h = max(1, round(orig_h * scale))
                if new_w < orig_w or new_h < orig_h:
                    was_downsampled = True

            orig_stream_len = len(doc.xref_stream_raw(xref))
            orig_cs = doc.xref_get_key(xref, "ColorSpace")[1]
            needs_cs_cleanup = orig_cs not in ("/DeviceRGB", "/DeviceGray")
            smask_info = extract_unshared_smask(doc, smask_xref, smask_parents) if was_downsampled else None

            task = (
                xref,
                target_mode,
                pdf_cs,
                orig_w,
                orig_h,
                samples,
                new_w,
                new_h,
                was_downsampled,
                WEB_JPEG_QUALITY,
                orig_stream_len,
                needs_cs_cleanup,
                smask_info,
                tmpdir,
            )
            fut = executor.submit(_worker_encode_web_image, task)
            in_flight[fut] = xref

        except Exception as exc:
            reporter.log(f"Skipped web image xref {xref}: {exc}", level="warn")
            skipped_count += 1
            completed += 1
            reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))

    drain(wait_all=True)

    reporter.log(
        f"Web images: {optimized_count} re-encoded ({downsampled_count} downsampled to {WEB_TARGET_DPI} PPI), "
        f"{skipped_count} kept as-is."
    )


def optimize_print_images(doc, executor, reporter, prog_start, prog_end):
    """Pass 2: Parallel print-safe 300 PPI cap. Preserves original color space & ICC profiles."""
    if not PRINT_CAP_OVERSIZED_DPI:
        reporter.set_progress(prog_end)
        return

    reporter.set_step(f"Pass 2/4: Checking print images for >{PRINT_DPI_THRESHOLD} PPI ({MAX_WORKERS} threads)...")
    smask_map, smask_parents, max_render_in, _ = collect_image_usage(doc)
    smask_xrefs = set(smask_parents.keys())

    items = [(x, dims) for x, dims in max_render_in.items() if x not in smask_xrefs]
    if not items:
        reporter.set_progress(prog_end)
        return

    total = len(items)
    completed = 0
    downsampled_count = 0
    kept_cmyk_jpeg_count = 0

    in_flight = {}
    max_in_flight = max(MAX_WORKERS * 2, 4)

    def drain(wait_all=False):
        nonlocal completed, downsampled_count, kept_cmyk_jpeg_count
        while in_flight:
            reporter.check_cancelled()
            done, _ = concurrent.futures.wait(
                in_flight.keys(),
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for fut in done:
                xref = in_flight.pop(fut)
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
                        downsampled_count += 1
                    elif status == "kept_cmyk":
                        kept_cmyk_jpeg_count += 1
                except Exception as exc:
                    reporter.log(f"Skipped print image xref {xref}: {exc}", level="warn")

            if not wait_all and len(in_flight) < max_in_flight:
                break

    for xref, (max_w_in, max_h_in) in items:
        reporter.check_cancelled()
        if len(in_flight) >= max_in_flight:
            drain(wait_all=False)

        try:
            if (
                doc.xref_get_key(xref, "ImageMask")[1].lower() == "true"
                or doc.xref_get_key(xref, "Mask")[0] != "null"
                or doc.xref_get_key(xref, "BitsPerComponent")[1] == "1"
            ):
                completed += 1
                reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
                continue

            _, cs_val = doc.xref_get_key(xref, "ColorSpace")
            if "/Indexed" in cs_val or "/Separation" in cs_val or "/DeviceN" in cs_val:
                completed += 1
                reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
                continue

            smask_xref = smask_map.get(xref, 0)
            if smask_xref > 0 and doc.xref_get_key(smask_xref, "Matte")[0] != "null":
                completed += 1
                reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
                continue

            pix = fitz.Pixmap(doc, xref)
            orig_w, orig_h = pix.width, pix.height

            if orig_w < MIN_IMAGE_PIXELS and orig_h < MIN_IMAGE_PIXELS:
                completed += 1
                reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
                continue

            eff_dpi = min(orig_w / max_w_in, orig_h / max_h_in)
            if eff_dpi <= PRINT_DPI_THRESHOLD:
                completed += 1
                reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
                continue

            scale = PRINT_TARGET_DPI / eff_dpi
            new_w = max(1, round(orig_w * scale))
            new_h = max(1, round(orig_h * scale))
            if new_w >= orig_w and new_h >= orig_h:
                completed += 1
                reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
                continue

            if pix.alpha:
                pix = fitz.Pixmap(pix, 0)

            n_comp = pix.colorspace.n if pix.colorspace else 0
            if n_comp not in (1, 3, 4):
                completed += 1
                reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))
                continue

            samples = pix.samples
            pix = None

            orig_stream_len = len(doc.xref_stream_raw(xref))
            smask_info = extract_unshared_smask(doc, smask_xref, smask_parents)

            task = (
                xref,
                n_comp,
                orig_w,
                orig_h,
                samples,
                new_w,
                new_h,
                orig_stream_len,
                PRINT_RGB_JPEG_QUALITY,
                smask_info,
            )
            fut = executor.submit(_worker_encode_print_image, task)
            in_flight[fut] = xref

        except Exception as exc:
            reporter.log(f"Skipped print image xref {xref}: {exc}", level="warn")
            completed += 1
            reporter.set_progress(prog_start + (prog_end - prog_start) * (completed / total))

    drain(wait_all=True)

    if downsampled_count:
        reporter.log(f"Print images: {downsampled_count} oversized image(s) capped to {PRINT_TARGET_DPI} PPI.")
    else:
        reporter.log(f"Print images: All images within {PRINT_TARGET_DPI} PPI print target (or kept lossless).")
    if kept_cmyk_jpeg_count:
        reporter.log(
            f"Note: {kept_cmyk_jpeg_count} high-PPI CMYK JPEG(s) were left untouched to avoid RIP color-inversion "
            f"or file bloat. Cap 'Maximum Image Resolution: 300 dpi' in Scribus export to shrink those at source.",
            level="warn",
        )


def run_print_preflight(pdf_path, reporter):
    """Read-only print preflight audit on the generated print PDF."""
    reporter.set_step("Pass 2/4: Running print preflight checks...")
    warnings = []

    doc = fitz.open(pdf_path)
    try:
        page_count = len(doc)
        file_mb = os.path.getsize(pdf_path) / (1024 * 1024)

        if file_mb > PRINT_MAX_SIZE_MB:
            warnings.append(f"File size is {file_mb:.1f} MB (exceeds {PRINT_MAX_SIZE_MB} MB upload cap).")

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

        _, smask_parents, max_render_in, xref_pages = collect_image_usage(doc)
        smask_xrefs = set(smask_parents.keys())
        low_res_hits = []
        rgb_count = 0

        for xref, (max_w_in, max_h_in) in max_render_in.items():
            if xref in smask_xrefs:
                continue
            try:
                if doc.xref_get_key(xref, "ImageMask")[1].lower() == "true":
                    continue
                if doc.xref_get_key(xref, "BitsPerComponent")[1] == "1":
                    continue
                pix = fitz.Pixmap(doc, xref)
                w, h = pix.width, pix.height
                n_comp = pix.colorspace.n if pix.colorspace else 0
                pix = None

                if w < MIN_IMAGE_PIXELS and h < MIN_IMAGE_PIXELS:
                    continue

                if n_comp == 3:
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

    finally:
        doc.close()

    if warnings:
        reporter.log("Print Preflight Warnings:", level="warn")
        for w in warnings:
            reporter.log(f"  - {w}", level="warn")
    else:
        reporter.log("Print Preflight Passed: No issues detected.", level="success")


def linearize_pdf(pdf_path, reporter):
    """Apply Fast Web View linearization via qpdf."""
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


def pass1_online(input_pdf, output_pdf, executor, tmpdir, reporter):
    reporter.set_step("Pass 1/4: Injecting hyperlinks...")
    reporter.set_progress(2)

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
            reporter.set_progress(2 + 14 * (page_idx / page_count))

            full_text = ""
            char_bboxes = []

            data = page.get_text("rawdict")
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

        optimize_web_images(doc, executor, tmpdir, reporter, prog_start=16, prog_end=35)

        reporter.check_cancelled()
        reporter.set_step("Pass 1/4: Saving & linearizing web PDF...")
        doc.save(output_pdf, garbage=4, deflate=True, clean=True)
    finally:
        doc.close()

    linearize_pdf(output_pdf, reporter)
    reporter.set_progress(40)

    orig_mb = os.path.getsize(input_pdf) / (1024 * 1024)
    out_mb = os.path.getsize(output_pdf) / (1024 * 1024)
    saved_pct = (1.0 - (out_mb / orig_mb)) * 100 if orig_mb > 0 else 0.0

    reporter.log(
        f"Pass 1 Complete -> {output_pdf} ({links_added} links | {orig_mb:.2f} MB -> {out_mb:.2f} MB, {saved_pct:.1f}% smaller)",
        level="success",
    )
    if DEBUG_MODE:
        reporter.log(f"DEBUG MODE ON: Red link boxes drawn in {output_pdf}", level="warn")


def pass2_print(input_pdf, output_pdf, executor, reporter):
    reporter.set_step("Pass 2/4: Preparing clean print-optimized PDF...")
    reporter.set_progress(42)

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

        optimize_print_images(doc, executor, reporter, prog_start=45, prog_end=58)

        reporter.check_cancelled()
        reporter.set_step("Pass 2/4: Saving print-optimized PDF...")
        doc.save(output_pdf, garbage=4, deflate=True)
    finally:
        doc.close()

    reporter.set_progress(61)
    run_print_preflight(output_pdf, reporter)
    reporter.set_progress(65)

    out_mb = os.path.getsize(output_pdf) / (1024 * 1024)
    reporter.log(f"Pass 2 Complete -> {output_pdf} ({out_mb:.2f} MB)", level="success")


def pass3_ondemand(print_pdf, output_pdf, reporter):
    """Build shrunk/shimmied print PDF from Pass 2 so /OutputIntents & optimizations carry over."""
    reporter.set_step(f"Pass 3/4: Scaling & shimming {ONDEMAND_SUFFIX} PDF...")
    reporter.set_progress(67)

    src_doc = fitz.open(print_pdf)
    dest_doc = fitz.open(print_pdf)
    try:
        orig_count = len(src_doc)
        scale_factor = 0.98

        for i in range(orig_count):
            reporter.check_cancelled()
            reporter.set_progress(67 + 15 * ((i + 1) / max(orig_count, 1)))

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

    reporter.set_progress(85)
    out_mb = os.path.getsize(output_pdf) / (1024 * 1024)
    reporter.log(f"Pass 3 Complete -> {output_pdf} ({out_mb:.2f} MB)", level="success")


def pass4_covers(input_pdf, base_name, executor, tmpdir, reporter):
    """Export Page 1 as MozJPEG + whichever of AVIF or WebP is smaller, encoded in parallel."""
    reporter.set_step("Pass 4/4: Rendering & encoding cover images in parallel...")
    reporter.set_progress(87)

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
        ("jpg", w, h, rgb_bytes, COVER_JPEG_QUALITY, COVER_AVIF_SPEED, tmpdir),
        ("webp", w, h, rgb_bytes, COVER_WEBP_QUALITY, COVER_AVIF_SPEED, tmpdir),
        ("avif", w, h, rgb_bytes, COVER_AVIF_QUALITY, COVER_AVIF_SPEED, tmpdir),
    ]

    futures = [executor.submit(_worker_encode_cover, t) for t in tasks]
    results = {}
    done_count = 0

    for fut in concurrent.futures.as_completed(futures):
        reporter.check_cancelled()
        fmt, data = fut.result()
        results[fmt] = data
        done_count += 1
        reporter.set_progress(87 + 12 * (done_count / len(tasks)))

    jpg_output = f"{base_name}-{COVER_SUFFIX}.jpg"
    avif_output = f"{base_name}-{COVER_SUFFIX}.avif"
    webp_output = f"{base_name}-{COVER_SUFFIX}.webp"

    with open(jpg_output, "wb") as f:
        f.write(results["jpg"])

    avif_bytes = results["avif"]
    webp_bytes = results["webp"]

    if len(avif_bytes) <= len(webp_bytes):
        winner_path, winner_bytes, winner_label = avif_output, avif_bytes, "AVIF"
        loser_path, loser_kb, loser_label = webp_output, len(webp_bytes) / 1024, "WebP"
    else:
        winner_path, winner_bytes, winner_label = webp_output, webp_bytes, "WebP"
        loser_path, loser_kb, loser_label = avif_output, len(avif_bytes) / 1024, "AVIF"

    with open(winner_path, "wb") as f:
        f.write(winner_bytes)

    if os.path.exists(loser_path):
        os.remove(loser_path)

    reporter.set_progress(100)
    jpg_kb = len(results["jpg"]) / 1024
    winner_kb = len(winner_bytes) / 1024
    reporter.log(
        f"Pass 4 Complete ({w}x{h}px) -> {jpg_output} ({jpg_kb:.0f} KB) & "
        f"{winner_path} ({winner_kb:.0f} KB; {winner_label} beat {loser_label} at {loser_kb:.0f} KB)",
        level="success",
    )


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

    os.chdir(os.path.dirname(os.path.abspath(__file__)))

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

    online_output = f"{base_name}-{ONLINE_SUFFIX}.pdf"
    print_output = f"{base_name}-{PRINT_SUFFIX}.pdf"
    ondemand_output = f"{base_name}-{ONDEMAND_SUFFIX}.pdf"

    reporter.set_file(input_file)

    # Prefer RAM-backed /dev/shm on Linux for MozJPEG scratch files
    shm_base = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None
    tmpdir = tempfile.mkdtemp(prefix="pydfal_", dir=shm_base)

    # Use 'spawn' so worker processes are safe inside a Tkinter GUI thread on Linux/macOS/Windows
    mp_ctx = multiprocessing.get_context("spawn")
    executor = concurrent.futures.ProcessPoolExecutor(max_workers=MAX_WORKERS, mp_context=mp_ctx)
    cancelled = False

    try:
        pass1_online(input_file, online_output, executor, tmpdir, reporter)
        pass2_print(input_file, print_output, executor, reporter)
        pass3_ondemand(print_output, ondemand_output, reporter)
        pass4_covers(input_file, base_name, executor, tmpdir, reporter)

        reporter.set_step("Finished! 3 PDFs + 2 Cover images generated.")
        reporter.log("All processes finished successfully!", level="success")
    except CancelledError:
        cancelled = True
        raise
    finally:
        executor.shutdown(wait=not cancelled, cancel_futures=True)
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
