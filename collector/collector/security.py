"""Güvenlik kontrolleri: HTTPS zorunluluğu, izinli alan adı, SSRF/path traversal/boyut sınırı."""

from __future__ import annotations

import hashlib
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50 MB

ALLOWED_HOST_SUFFIXES = (
    "osym.gov.tr",
    "kamuilan.sbb.gov.tr",
    "yerelyonetimler.csb.gov.tr",
    "ilan.gov.tr",
    "kariyerkapisi.gov.tr",
    "isealimkariyerkapisi.cbiko.gov.tr",
    "iskur.gov.tr",
    "resmigazete.gov.tr",
    "yok.gov.tr",
    "adalet.gov.tr",
    "saglik.gov.tr",
    "personeltemin.msb.gov.tr",
    "msb.gov.tr",
    "msu.edu.tr",
    "pa.edu.tr",
    "egm.gov.tr",
    "jandarma.gov.tr",
    "jsga.edu.tr",
    "sg.gov.tr",
    "ogm.gov.tr",
    "diyanet.gov.tr",
    "gsb.gov.tr",
    "ms.hmb.gov.tr",
    "mevzuat.gov.tr",
    "ticaret.gov.tr",
    "afad.gov.tr",
)

FORBIDDEN_SCHEMES = ("javascript", "file", "data", "ftp", "gopher")


def validate_official_url(url: str, allowed_suffixes: tuple[str, ...] = ALLOWED_HOST_SUFFIXES) -> str:
    """Yalnızca HTTPS ve izinli resmî alan adlarına izin verir."""
    if not url or not isinstance(url, str):
        raise ValueError("Boş veya geçersiz URL.")
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme != "https" or scheme in FORBIDDEN_SCHEMES:
        raise ValueError(f"Güvenli olmayan URL şeması reddedildi: {scheme!r}")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError("URL alan adı eksik.")
    # IP adresleri ve localhost (SSRF koruması)
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", host):
        raise ValueError(f"SSRF koruması: doğrudan IP/localhost reddedildi ({host}).")
    if not any(host == suffix or host.endswith("." + suffix) for suffix in allowed_suffixes):
        raise ValueError(f"İzinli olmayan alan adı reddedildi: {host}")
    return url.strip()


def safe_local_filename(name: str, fallback: str = "document.pdf") -> str:
    """Path traversal saldırılarını engeller."""
    base = os.path.basename(name or "").strip()
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    if not base or ".." in base:
        return fallback
    return base[:140]


def ensure_within_directory(base_dir: Path, target_path: Path) -> Path:
    resolved_base = base_dir.resolve()
    resolved_target = target_path.resolve()
    if not str(resolved_target).startswith(str(resolved_base) + os.sep):
        raise ValueError(f"Dizin dışına erişim engellendi: {resolved_target}")
    return resolved_target


def compute_sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_pdf_bytes(data: bytes, max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES) -> None:
    if len(data) == 0:
        raise ValueError("İndirilen PDF dosyası boş.")
    if len(data) > max_bytes:
        raise ValueError(f"PDF boyutu sınırı aştı: {len(data)} > {max_bytes}")
    # Standart PDF imzası (%PDF-) ilk 1024 baytta olmalı
    if b"%PDF-" not in data[:1024]:
        raise ValueError("Geçersiz dosya biçimi: PDF başlık imzası (%PDF-) bulunamadı.")


def safe_parse_xml(xml_text: str) -> ET.Element:
    """XXE / DTD varlık genişletme saldırılarını engeller."""
    lowered = xml_text.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        raise ValueError("Güvenlik: XML DOCTYPE/ENTITY bildirimi reddedildi (XXE koruması).")
    return ET.fromstring(xml_text)


def sanitize_text(text: str | None) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    return re.sub(r"\s+", " ", cleaned).strip()
