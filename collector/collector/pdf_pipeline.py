"""Deterministik PDF indirme (ETag/Last-Modified/SHA-256) ve Ghostscript txtwrite çıkarımı."""

from __future__ import annotations

import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from .models import now_istanbul_iso
from .security import (
    DEFAULT_MAX_DOWNLOAD_BYTES,
    compute_sha256_bytes,
    ensure_within_directory,
    safe_local_filename,
    validate_official_url,
    validate_pdf_bytes,
)

DEFAULT_UA = "LiyakatCollector/2.0 (+https://github.com/liyakat-app; public-benefit-info)"


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Yönlendirmelerde HTTPS ve izinli alan adı kontrolü uygular."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_official_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_public_pdf(
    url: str,
    dest_dir: Path,
    filename_hint: str,
    etag: str | None = None,
    last_modified: str | None = None,
    max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    timeout_s: int = 25,
    max_retries: int = 3,
    backoff_base_s: float = 1.5,
) -> dict:
    """Yetkili kamusal PDF'i koşullu isteklerle indirir; değişmeyen dosyayı tekrar indirmez."""
    safe_url = validate_official_url(url)
    dest_dir.mkdir(parents=True, exist_ok=True)
    local_name = safe_local_filename(filename_hint, "document.pdf")
    target = ensure_within_directory(dest_dir, dest_dir / local_name)

    opener = urllib.request.build_opener(SafeRedirectHandler())
    headers = {"User-Agent": DEFAULT_UA}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(safe_url, headers=headers, method="GET")
            with opener.open(req, timeout=timeout_s) as resp:
                resolved = validate_official_url(resp.geturl())
                cl = resp.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    raise ValueError(f"Content-Length sınırı aşıldı: {cl}")
                chunks: list[bytes] = []
                total = 0
                while True:
                    block = resp.read(65536)
                    if not block:
                        break
                    total += len(block)
                    if total > max_bytes:
                        raise ValueError(f"İndirme boyutu sınırı aşıldı: {total}")
                    chunks.append(block)
                data = b"".join(chunks)
                validate_pdf_bytes(data, max_bytes=max_bytes)
                target.write_bytes(data)
                return {
                    "status": "DOWNLOADED",
                    "original_url": safe_url,
                    "resolved_url": resolved,
                    "local_path": str(target),
                    "file_size_bytes": len(data),
                    "sha256": compute_sha256_bytes(data),
                    "etag": resp.headers.get("ETag"),
                    "last_modified": resp.headers.get("Last-Modified"),
                    "retrieved_at_iso": now_istanbul_iso(),
                }
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return {
                    "status": "NOT_MODIFIED",
                    "original_url": safe_url,
                    "resolved_url": safe_url,
                    "local_path": str(target) if target.exists() else None,
                    "retrieved_at_iso": now_istanbul_iso(),
                }
            if e.code in (401, 403):
                return {"status": "ACCESS_RESTRICTED", "http_code": e.code, "original_url": safe_url}
            last_err = e
        except Exception as e:
            last_err = e
        if attempt < max_retries - 1:
            time.sleep(backoff_base_s * (2 ** attempt))

    raise RuntimeError(f"PDF indirilemedi ({safe_url}): {last_err}")


def extract_pages_with_ghostscript(
    pdf_path: Path,
    timeout_s: int = 120,
    wide_table: bool = False,
) -> list[str]:
    """Ghostscript -dSAFER ile sayfa sınırlarını koruyarak UTF-8 metin çıkarır."""
    if not pdf_path.exists():
        raise FileNotFoundError(pdf_path)
    out_txt = pdf_path.with_suffix(".gs.txt")
    cmd = [
        "gs",
        "-q",
        "-dNOPAUSE",
        "-dBATCH",
        "-dSAFER",
        "-dTextFormat=3",
    ]
    if wide_table:
        cmd.extend(["-dDEVICEWIDTHPOINTS=2400", "-dDEVICEHEIGHTPOINTS=1000"])
    cmd.extend([
        "-sDEVICE=txtwrite",
        f"-sOutputFile={out_txt}",
        str(pdf_path),
    ])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Ghostscript hatası (kod {res.returncode}): {res.stderr[:240]}")
    text = out_txt.read_text(encoding="utf-8", errors="replace")
    # Ghostscript sayfa sonu karakteri (\f) ile sayfaları ayırır
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    return pages


def needs_ocr_review(pages: list[str]) -> bool:
    """Metin katmanı olmayan (taranmış) PDF'leri karantina için tespit eder."""
    if not pages:
        return True
    non_empty_chars = sum(len(p.strip()) for p in pages)
    return non_empty_chars < max(40, len(pages) * 15)
