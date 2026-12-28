#!/usr/bin/env python3
"""
Stage 5.7.2 — Zero-cost, open-source, Turkish-first universal PDF & OCR pipeline.

Dependencies (all free & open-source; zero paid APIs, zero cloud OCR, zero Android OCR):
  - Tesseract OCR (Apache-2.0) + `tur` & `eng` traineddata (+ `osd` for rotation)
  - Poppler utils (`pdfinfo`, `pdftotext`, `pdftoppm`) (GPL-2/3)
  - Pillow (`PIL`) (HPND)
  - Optional Ghostscript fallback (already in collector/requirements.lock)

Security & resource guarantees:
  - Subprocess calls ALWAYS use argument lists (`shell=False`) with validated temp paths.
  - Strict limits on document bytes, page count, rendered pixels, OCR timeout, and retries.
  - Content-addressed persistent cache keyed by SHA-256 + engine/lang/dpi/preprocess/parser versions.
  - Never fabricates OCR output when dependencies are missing or a page fails.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

try:
    from PIL import Image, ImageFilter, ImageOps, ImageChops
    HAS_PIL = True
except ImportError:
    Image = None  # type: ignore
    ImageFilter = None  # type: ignore
    ImageOps = None  # type: ignore
    HAS_PIL = False

PIPELINE_VERSION = "stage5.7.2-ocr-v1"
PREPROCESS_VERSION = "pil-tur-v1"
PARSER_VERSION = "tur-extractor-v1"


@dataclass
class OcrLimits:
    max_doc_bytes: int = 25 * 1024 * 1024
    max_pages_per_batch: int = 25
    default_dpi: int = 250
    fallback_dpi: int = 300
    max_pixels_per_page: int = 18_000_000
    page_timeout_seconds: float = 45.0
    total_timeout_seconds: float = 420.0
    max_workers: int = 2
    max_retries: int = 1
    min_native_chars_per_page: int = 60
    min_acceptable_confidence: float = 55.0


def probe_ocr_environment() -> dict[str, Any]:
    """Probes installed free OCR tools and Turkish language availability truthfully."""
    tesseract_bin = shutil.which("tesseract")
    pdftoppm_bin = shutil.which("pdftoppm")
    pdfinfo_bin = shutil.which("pdfinfo")
    pdftotext_bin = shutil.which("pdftotext")
    gs_bin = shutil.which("gs")

    tesseract_version = None
    langs: list[str] = []
    if tesseract_bin:
        try:
            r = subprocess.run([tesseract_bin, "--version"], capture_output=True, text=True, timeout=10)
            if r.returncode == 0 and r.stdout:
                tesseract_version = r.stdout.splitlines()[0].strip()
        except Exception:  # noqa: BLE001
            pass
        try:
            r = subprocess.run([tesseract_bin, "--list-langs"], capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                for line in (r.stdout or "").splitlines():
                    s = line.strip()
                    if s and not s.lower().startswith("list of available"):
                        langs.append(s)
        except Exception:  # noqa: BLE001
            pass

    return {
        "tesseract_available": bool(tesseract_bin),
        "tesseract_version": tesseract_version,
        "available_languages": sorted(langs),
        "tur_available": "tur" in langs,
        "eng_available": "eng" in langs,
        "osd_available": "osd" in langs,
        "pdftoppm_available": bool(pdftoppm_bin),
        "pdfinfo_available": bool(pdfinfo_bin),
        "pdftotext_available": bool(pdftotext_bin),
        "ghostscript_available": bool(gs_bin),
        "pillow_available": HAS_PIL,
        "ocr_ready": bool(tesseract_bin and "tur" in langs and pdftoppm_bin and HAS_PIL),
    }


def _text_quality_score(text: str) -> tuple[bool, float, str]:
    """Evaluates whether an extracted native PDF text layer is genuinely usable."""
    stripped = re.sub(r"\s+", " ", text or "").strip()
    if len(stripped) < 40:
        return False, 0.0, "TOO_SHORT_OR_EMPTY"
    printable = sum(1 for ch in stripped if ch.isprintable())
    alnum = sum(1 for ch in stripped if ch.isalnum())
    replacement = stripped.count("\ufffd")
    cid_tokens = len(re.findall(r"\(cid:\d+\)", stripped))
    ratio_printable = printable / max(1, len(stripped))
    ratio_alnum = alnum / max(1, len(stripped))
    if replacement > 3 or cid_tokens > 3:
        return False, 0.1, "MOJIBAKE_OR_CID_ENCODING"
    if ratio_printable < 0.9 or ratio_alnum < 0.35:
        return False, round(ratio_alnum, 2), "LOW_ALNUM_RATIO"
    return True, round(min(1.0, ratio_alnum * 1.4), 2), "USABLE_NATIVE_TEXT"


def get_pdf_info(pdf_path: str, timeout: float = 15.0) -> dict[str, Any]:
    """Reads PDF page count and basic metadata safely via pdfinfo (Poppler)."""
    pdfinfo_bin = shutil.which("pdfinfo")
    if not pdfinfo_bin:
        raw = open(pdf_path, "rb").read()
        return {
            "page_count": max(0, len(re.findall(rb"/Type\s*/Page\b", raw))),
            "font_count": len(re.findall(rb"/Type\s*/Font\b", raw)),
            "encrypted": b"/Encrypt" in raw,
            "producer": None,
            "method": "regex_fallback",
        }
    try:
        r = subprocess.run([pdfinfo_bin, pdf_path], capture_output=True, text=True, timeout=timeout)
        pages = 0
        encrypted = False
        producer = None
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                if line.startswith("Pages:"):
                    val = line.split(":", 1)[1].strip()
                    if val.isdigit():
                        pages = int(val)
                elif line.startswith("Encrypted:"):
                    encrypted = line.split(":", 1)[1].strip().lower().startswith("yes")
                elif line.startswith("Producer:"):
                    producer = line.split(":", 1)[1].strip()
        return {
            "page_count": pages,
            "encrypted": encrypted,
            "producer": producer,
            "method": "pdfinfo",
        }
    except Exception as exc:  # noqa: BLE001
        return {"page_count": 0, "encrypted": False, "error": str(exc)[:180], "method": "pdfinfo_error"}


def extract_native_page_text(pdf_path: str, page_num: int, timeout: float = 15.0) -> str:
    """Extracts native PDF text for a single 1-indexed page via pdftotext -layout."""
    pdftotext_bin = shutil.which("pdftotext")
    if not pdftotext_bin:
        return ""
    try:
        r = subprocess.run(
            [pdftotext_bin, "-f", str(page_num), "-l", str(page_num), "-layout", pdf_path, "-"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return r.stdout if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def render_pdf_page_to_png(
    pdf_path: str,
    page_num: int,
    out_prefix: str,
    dpi: int,
    timeout: float = 25.0,
) -> str | None:
    """Renders a single PDF page to PNG safely using pdftoppm."""
    pdftoppm_bin = shutil.which("pdftoppm")
    if not pdftoppm_bin:
        return None
    try:
        r = subprocess.run(
            [pdftoppm_bin, "-png", "-r", str(dpi), "-scale-to", "3600", "-f", str(page_num), "-l", str(page_num), "-singlefile", pdf_path, out_prefix],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        png_path = f"{out_prefix}.png"
        if r.returncode == 0 and os.path.exists(png_path):
            return png_path
        return None
    except Exception:  # noqa: BLE001
        return None


def detect_orientation_degrees(image_path: str, timeout: float = 12.0) -> int:
    """Uses Tesseract OSD (--psm 0) to detect 90/180/270 rotation when available."""
    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin:
        return 0
    try:
        r = subprocess.run(
            [tesseract_bin, image_path, "stdout", "--psm", "0", "-l", "osd"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if r.returncode == 0:
            m_rot = re.search(r"Rotate:\s*(\d+)", r.stdout)
            m_conf = re.search(r"Orientation confidence:\s*([0-9.]+)", r.stdout)
            if m_rot and m_conf:
                deg = int(m_rot.group(1))
                conf = float(m_conf.group(1))
                if deg in (90, 180, 270) and conf >= 2.0:
                    return deg
    except Exception:  # noqa: BLE001
        pass
    return 0


def preprocess_page_image(
    raw_png_path: str,
    out_png_path: str,
    max_pixels: int,
    rotate_degrees: int = 0,
    aggressive: bool = False,
) -> dict[str, Any]:
    """
    Gentle Turkish-safe preprocessing preserving punctuation, diacritics, and table borders.
    Never modifies the original raw rendered image.
    """
    if not HAS_PIL or Image is None or ImageOps is None or ImageFilter is None:
        shutil.copyfile(raw_png_path, out_png_path)
        return {"preprocessed": False, "reason": "PIL_UNAVAILABLE"}

    with Image.open(raw_png_path) as im:
        orig_w, orig_h = im.size
        # Downscale only if exceeding decompression bomb pixel guard
        if orig_w * orig_h > max_pixels:
            scale = (max_pixels / float(orig_w * orig_h)) ** 0.5
            im = im.resize((max(1, int(orig_w * scale)), max(1, int(orig_h * scale))), Image.Resampling.LANCZOS)
        if rotate_degrees in (90, 180, 270):
            # PIL rotate is counter-clockwise; Tesseract Rotate is clockwise
            im = im.rotate(-rotate_degrees, expand=True)
        gray = ImageOps.grayscale(im)
        enhanced = ImageOps.autocontrast(gray, cutoff=1)
        if aggressive:
            # Gentle denoise + soft threshold keeping thin Turkish diacritics
            enhanced = enhanced.filter(ImageFilter.MedianFilter(size=3))
            enhanced = enhanced.point(lambda px: 255 if px > 175 else 0)
        else:
            enhanced = enhanced.filter(ImageFilter.SHARPEN)
        w, h = enhanced.size
        enhanced.save(out_png_path, format="PNG")
        return {
            "preprocessed": True,
            "original_size": [orig_w, orig_h],
            "processed_size": [w, h],
            "rotated_degrees": rotate_degrees,
            "aggressive_threshold": aggressive,
        }


def _ek1_grid_cleanup(image_path, output_path):
    with Image.open(image_path) as image:
        g = ImageOps.autocontrast(ImageOps.grayscale(image), cutoff=1)
        g = g.crop((0, 0, g.width, int(g.height * 0.46)))
        b = g.point(lambda p: 255 if p < 175 else 0)
        masks = []
        for horizontal in (True, False):
            def shift(x, n):
                return ImageChops.offset(x, n if horizontal else 0, 0 if horizontal else n)
            m = b
            for n in (1, 2, 4, 8, 16, 32, 64):
                m = ImageChops.darker(m, shift(m, n))
            for n in (-1, -2, -4, -8, -16, -32, -64):
                m = ImageChops.lighter(m, shift(m, n))
            masks.append(m)
        mask = ImageChops.lighter(*masks).filter(ImageFilter.MaxFilter(3))
        ImageChops.lighter(g, mask).save(output_path, format="PNG")


def run_tesseract_tsv(
    image_path: str,
    lang: str = "tur",
    psm: int = 6,
    timeout: float = 40.0,
) -> dict[str, Any]:
    """
    Runs Tesseract outputting TSV (page, block, par, line, word, bbox, conf, text).
    Reconstructs layout-aware lines preserving table reading order.
    """
    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin:
        return {"ok": False, "error": "TESSERACT_NOT_INSTALLED", "text": "", "lines": [], "mean_confidence": 0.0}
    try:
        r = subprocess.run(
            [
                tesseract_bin,
                image_path,
                "stdout",
                "-l",
                lang,
                "--oem",
                "1",
                "--psm",
                str(psm),
                "-c",
                "preserve_interword_spaces=1",
                "tsv",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "OMP_THREAD_LIMIT": "2"},
        )
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr or f"rc={r.returncode}")[:240], "text": "", "lines": [], "mean_confidence": 0.0}

        words: list[dict[str, Any]] = []
        confs: list[float] = []
        lines_map: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
        rows = (r.stdout or "").splitlines()
        for row in rows[1:]:
            parts = row.split("\t")
            if len(parts) < 12:
                continue
            level = parts[0]
            if level != "5":
                continue
            text = parts[11].strip()
            if not text:
                continue
            try:
                block_num = int(parts[2])
                par_num = int(parts[3])
                line_num = int(parts[4])
                left, top, width, height = int(parts[6]), int(parts[7]), int(parts[8]), int(parts[9])
                conf = float(parts[10])
            except ValueError:
                continue
            if conf >= 0:
                confs.append(conf)
            item = {
                "text": text,
                "conf": round(conf, 1),
                "bbox": [left, top, left + width, top + height],
                "block": block_num,
                "par": par_num,
                "line": line_num,
            }
            words.append(item)
            lines_map.setdefault((block_num, par_num, line_num), []).append(item)

        # Group words into visual lines using vertical midpoint tolerance for table alignment
        reconstructed_lines: list[dict[str, Any]] = []
        sorted_line_keys = sorted(
            lines_map.keys(),
            key=lambda k: (min(w["bbox"][1] for w in lines_map[k]), min(w["bbox"][0] for w in lines_map[k])),
        )
        for k in sorted_line_keys:
            wlist = sorted(lines_map[k], key=lambda w: w["bbox"][0])
            text_line = " ".join(w["text"] for w in wlist)
            x0 = min(w["bbox"][0] for w in wlist)
            y0 = min(w["bbox"][1] for w in wlist)
            x1 = max(w["bbox"][2] for w in wlist)
            y1 = max(w["bbox"][3] for w in wlist)
            lconfs = [w["conf"] for w in wlist if w["conf"] >= 0]
            reconstructed_lines.append({
                "text": text_line,
                "bbox": [x0, y0, x1, y1],
                "mean_conf": round(sum(lconfs) / len(lconfs), 1) if lconfs else 0.0,
                "word_count": len(wlist),
                "words": wlist,
            })

        # Build table-aware row groups (merge segments sharing nearly identical Y center)
        row_groups: list[list[dict[str, Any]]] = []
        for ln in sorted(reconstructed_lines, key=lambda x: ((x["bbox"][1] + x["bbox"][3]) / 2.0, x["bbox"][0])):
            yc = (ln["bbox"][1] + ln["bbox"][3]) / 2.0
            lh = max(12.0, ln["bbox"][3] - ln["bbox"][1])
            placed = False
            for grp in reversed(row_groups[-3:]):
                gyc = sum((g["bbox"][1] + g["bbox"][3]) / 2.0 for g in grp) / len(grp)
                if abs(yc - gyc) <= lh * 0.55:
                    grp.append(ln)
                    placed = True
                    break
            if not placed:
                row_groups.append([ln])

        merged_text_lines: list[str] = []
        for grp in row_groups:
            grp_sorted = sorted(grp, key=lambda x: x["bbox"][0])
            if len(grp_sorted) > 1:
                merged_text_lines.append(" | ".join(g["text"] for g in grp_sorted))
            else:
                merged_text_lines.append(grp_sorted[0]["text"])

        mean_conf = round(sum(confs) / len(confs), 1) if confs else 0.0
        return {
            "ok": True,
            "lang": lang,
            "psm": psm,
            "word_count": len(words),
            "char_count": sum(len(w["text"]) for w in words),
            "mean_confidence": mean_conf,
            "lines": [
                {
                    "text": l["text"],
                    "bbox": l["bbox"],
                    "mean_conf": l["mean_conf"],
                }
                for l in reconstructed_lines
            ],
            "words": words,
            "table_rows": [
                " | ".join(g["text"] for g in sorted(grp, key=lambda x: x["bbox"][0]))
                for grp in row_groups
            ],
            "text": "\n".join(merged_text_lines),
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "OCR_TIMEOUT", "text": "", "lines": [], "mean_confidence": 0.0}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"[:240], "text": "", "lines": [], "mean_confidence": 0.0}


class DocumentCache:
    """Content-addressed persistent JSON cache for OCR + extraction results."""

    def __init__(self, cache_dir: str) -> None:
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()

    def make_key(
        self,
        doc_sha256: str,
        lang: str,
        dpi: int,
        tesseract_version: str | None,
    ) -> str:
        raw = f"{doc_sha256}|{PIPELINE_VERSION}|{PREPROCESS_VERSION}|{PARSER_VERSION}|ek1-stage585-v1|{lang}|{dpi}|{tesseract_version or 'none'}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _path_for(self, key: str) -> str:
        return os.path.join(self.cache_dir, f"{key}.json")

    def get(self, key: str) -> dict[str, Any] | None:
        p = self._path_for(key)
        if os.path.exists(p):
            try:
                data = json.load(open(p, encoding="utf-8"))
                with self._lock:
                    self.hits += 1
                return data
            except Exception:  # noqa: BLE001
                return None
        with self._lock:
            self.misses += 1
        return None

    def put(self, key: str, value: dict[str, Any]) -> None:
        p = self._path_for(key)
        tmp = f"{p}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False)
        os.replace(tmp, p)


def process_pdf_document(
    pdf_bytes: bytes,
    source_url: str = "",
    limits: OcrLimits | None = None,
    cache: DocumentCache | None = None,
    lang_primary: str = "tur",
    lang_fallback: str = "tur+eng",
    env_probe: dict[str, Any] | None = None,
    max_pages_override: int | None = None,
    start_page: int = 1,
) -> dict[str, Any]:
    """
    Processes a PDF end-to-end with page-level native text detection, selective Turkish OCR,
    bounded fallback attempts, TSV layout reconstruction, and content-addressed caching.
    """
    started = time.monotonic()
    lim = limits or OcrLimits()
    def remaining_timeout(cap):
        return max(0.01, min(cap, lim.total_timeout_seconds - (time.monotonic() - started)))
    env = env_probe or probe_ocr_environment()
    doc_sha = hashlib.sha256(pdf_bytes).hexdigest()

    if pdf_bytes[:5] != b"%PDF-":
        return {
            "ok": False,
            "error": "NOT_A_PDF",
            "source_url": source_url,
            "sha256": doc_sha,
            "byte_size": len(pdf_bytes),
        }
    if len(pdf_bytes) > lim.max_doc_bytes:
        return {
            "ok": False,
            "error": "DOCUMENT_TOO_LARGE",
            "source_url": source_url,
            "sha256": doc_sha,
            "byte_size": len(pdf_bytes),
            "max_doc_bytes": lim.max_doc_bytes,
        }

    cache_key = None
    if cache is not None:
        cache_key = cache.make_key(doc_sha, f"{lang_primary}:{lang_fallback}:{start_page}:{max_pages_override}:{lim.max_pages_per_batch}:{lim.fallback_dpi}:{lim.max_pixels_per_page}:{lim.min_native_chars_per_page}:{lim.min_acceptable_confidence}:{lim.max_retries}:{lim.page_timeout_seconds}:{lim.total_timeout_seconds}", lim.default_dpi, env.get("tesseract_version"))
        hit = cache.get(cache_key)
        if hit is not None:
            out = dict(hit)
            out["cache_hit"] = True
            return out

    with tempfile.TemporaryDirectory(prefix="liyakat_ocr_") as td:
        pdf_path = os.path.join(td, "input.pdf")
        with open(pdf_path, "wb") as f:
            f.write(pdf_bytes)

        info = get_pdf_info(pdf_path, timeout=remaining_timeout(min(15.0, lim.page_timeout_seconds)))
        total_pages = int(info.get("page_count") or 0)
        if info.get("encrypted"):
            return {
                "ok": False,
                "error": "ENCRYPTED_PDF",
                "source_url": source_url,
                "sha256": doc_sha,
                "byte_size": len(pdf_bytes),
                "page_count": total_pages,
            }

        page_limit = min(total_pages, start_page - 1 + (max_pages_override or lim.max_pages_per_batch)) if total_pages > 0 else 0
        pages_out: list[dict[str, Any]] = []
        native_pages = 0
        ocr_pages = 0
        failed_pages = 0

        for page_num in range(start_page, page_limit + 1):
            if (time.monotonic() - started) > lim.total_timeout_seconds:
                pages_out.append({
                    "page_number": page_num,
                    "method": "SKIPPED_TOTAL_TIMEOUT",
                    "ok": False,
                    "text": "",
                    "mean_confidence": 0.0,
                })
                failed_pages += 1
                continue

            p_start = time.monotonic()
            native_txt = extract_native_page_text(pdf_path, page_num, timeout=remaining_timeout(min(15.0, lim.page_timeout_seconds)))
            is_usable, n_score, n_reason = _text_quality_score(native_txt)
            if is_usable and len(re.sub(r"\s+", "", native_txt)) >= lim.min_native_chars_per_page:
                native_pages += 1
                pages_out.append({
                    "page_number": page_num,
                    "ok": True,
                    "method": "NATIVE_TEXT",
                    "native_quality_score": n_score,
                    "native_reason": n_reason,
                    "mean_confidence": None,
                    "elapsed_seconds": round(time.monotonic() - p_start, 2),
                    "text": native_txt.strip(),
                    "lines": [
                        {"text": ln.strip(), "bbox": None, "mean_conf": None}
                        for ln in native_txt.splitlines()
                        if ln.strip()
                    ],
                })
                continue

            # Page requires OCR fallback
            if not env.get("ocr_ready"):
                failed_pages += 1
                pages_out.append({
                    "page_number": page_num,
                    "ok": False,
                    "method": "OCR_UNAVAILABLE",
                    "native_reason": n_reason,
                    "error": "TESSERACT_OR_TUR_MISSING",
                    "text": "",
                    "mean_confidence": 0.0,
                })
                continue

            raw_prefix = os.path.join(td, f"p{page_num}_raw")
            raw_png = render_pdf_page_to_png(pdf_path, page_num, raw_prefix, dpi=lim.default_dpi, timeout=remaining_timeout(lim.page_timeout_seconds))
            if not raw_png:
                failed_pages += 1
                pages_out.append({
                    "page_number": page_num,
                    "ok": False,
                    "method": "RENDER_FAILED",
                    "error": "PDFTOPPM_FAILED",
                    "text": "",
                    "mean_confidence": 0.0,
                })
                continue

            rot = detect_orientation_degrees(raw_png, timeout=remaining_timeout(min(6.0, lim.page_timeout_seconds))) if env.get("osd_available") else 0
            proc_png = os.path.join(td, f"p{page_num}_proc.png")
            prep_meta = preprocess_page_image(
                raw_png, proc_png, max_pixels=lim.max_pixels_per_page, rotate_degrees=rot, aggressive=False
            )

            best = run_tesseract_tsv(proc_png, lang=lang_primary, psm=6, timeout=remaining_timeout(lim.page_timeout_seconds))
            attempts = 1

            # Bounded fallback: retry at higher DPI / tur+eng / aggressive threshold if confidence low or sparse
            if (
                lim.max_retries >= 1
                and (not best.get("ok") or best.get("mean_confidence", 0.0) < lim.min_acceptable_confidence or best.get("word_count", 0) < 12)
            ):
                attempts += 1
                fb_prefix = os.path.join(td, f"p{page_num}_fb")
                fb_raw = render_pdf_page_to_png(pdf_path, page_num, fb_prefix, dpi=lim.fallback_dpi, timeout=remaining_timeout(lim.page_timeout_seconds))
                fb_src = fb_raw or raw_png
                fb_proc = os.path.join(td, f"p{page_num}_fb_proc.png")
                preprocess_page_image(
                    fb_src, fb_proc, max_pixels=lim.max_pixels_per_page, rotate_degrees=rot, aggressive=True
                )
                fb_lang = lang_fallback if env.get("eng_available") else lang_primary
                alt = run_tesseract_tsv(fb_proc, lang=fb_lang, psm=4, timeout=remaining_timeout(lim.page_timeout_seconds))
                if alt.get("ok") and (
                    not best.get("ok")
                    or (alt.get("mean_confidence", 0.0) * max(1, alt.get("word_count", 0))
                        > best.get("mean_confidence", 0.0) * max(1, best.get("word_count", 0)))
                ):
                    best = alt
                    prep_meta["fallback_used"] = True
                    prep_meta["fallback_lang"] = fb_lang
                    prep_meta["fallback_dpi"] = lim.fallback_dpi

            ek1_candidates = []
            from .iskur_ek1_evidence import looks_ek1, extract, header, structural_form, extract_labeled_line
            if best.get("ok") and looks_ek1(best.get("text", "")) and HAS_PIL:
                try:
                    crop = os.path.join(td, f"p{page_num}_ek1.png")
                    _ek1_grid_cleanup(proc_png, crop)
                    passes = [run_tesseract_tsv(crop, lang=lang_primary, psm=psm,
                              timeout=remaining_timeout(min(10, lim.page_timeout_seconds))) for psm in (6, 11)]
                    confirmed = any(header(x.get("text", "")) or structural_form(x.get("text", "")) for x in [best, *passes])
                    candidates = [c for x in [best, *passes] for c in extract({**x, "page_number": page_num}, confirmed)]
                    candidates += [c for x in [best, *passes] for c in extract_labeled_line({**x, "page_number": page_num}, confirmed)]
                    if len({(x["title"], x["quota"]) for x in candidates}) == 1:
                        ek1_candidates = [candidates[0]]
                except (OSError, ValueError, RuntimeError):
                    pass
            if best.get("ok"):
                ocr_pages += 1
            else:
                failed_pages += 1

            pages_out.append({
                "page_number": page_num,
                "ok": bool(best.get("ok")),
                "method": "OCR_TESSERACT_TSV",
                "native_reason": n_reason,
                "ocr_lang": best.get("lang", lang_primary),
                "ocr_psm": best.get("psm", 6),
                "attempts": attempts,
                "word_count": best.get("word_count", 0),
                "char_count": best.get("char_count", 0),
                "mean_confidence": best.get("mean_confidence", 0.0),
                "preprocessing": prep_meta,
                "elapsed_seconds": round(time.monotonic() - p_start, 2),
                "error": best.get("error"),
                "text": best.get("text", ""),
                "table_rows": best.get("table_rows", []),
                "ek1_candidates": ek1_candidates,
                "lines": best.get("lines", []),
            })

    doc_type = (
        "NATIVE_TEXT_PDF" if (native_pages > 0 and ocr_pages == 0)
        else "SCANNED_IMAGE_PDF" if (ocr_pages > 0 and native_pages == 0)
        else "MIXED_PDF" if (ocr_pages > 0 and native_pages > 0)
        else "UNPROCESSED_OR_EMPTY"
    )
    ocr_confs = [p["mean_confidence"] for p in pages_out if p["method"] == "OCR_TESSERACT_TSV" and p["ok"]]
    elapsed = round(time.monotonic() - started, 2)

    result = {
        "ok": (native_pages + ocr_pages) > 0,
        "source_url": source_url,
        "sha256": doc_sha,
        "byte_size": len(pdf_bytes),
        "total_pages": total_pages,
        "pages_processed": len(pages_out),
        "pages_truncated_by_batch_limit": total_pages > page_limit,
        "native_pages": native_pages,
        "ocr_pages": ocr_pages,
        "failed_pages": failed_pages,
        "document_type": doc_type,
        "mean_ocr_confidence": round(sum(ocr_confs) / len(ocr_confs), 1) if ocr_confs else None,
        "elapsed_seconds": elapsed,
        "pipeline_version": PIPELINE_VERSION,
        "preprocess_version": PREPROCESS_VERSION,
        "parser_version": PARSER_VERSION,
        "tesseract_version": env.get("tesseract_version"),
        "processed_at_iso": datetime.now(timezone.utc).isoformat(),
        "cache_hit": False,
        "pages": pages_out,
    }

    if cache is not None and cache_key is not None and result["ok"] and not result["failed_pages"]:
        cache.put(cache_key, result)

    return result
