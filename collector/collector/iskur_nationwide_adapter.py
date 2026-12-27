#!/usr/bin/env python3
"""
Stage 5.7.1 — Production-grade nationwide (81-province) İŞKUR Kurumdışı Kamu İşçi adapter.

Zero PyPI runtime dependencies (Python 3.11 stdlib + optional local Ghostscript -dSAFER).
- Discovers all 81 provinces directly from the official SVG map (<g data-plakakodu="...">).
- Strict HTTPS host allowlist (iskur.gov.tr) with safe percent-encoding for Turkish characters.
- Polite cookie-jar session, bounded concurrency, per-request rate limiting, exponential backoff.
- Conditional HTTP (If-None-Match / If-Modified-Since), HTML listing fingerprint & PDF SHA-256 caching.
- Exact DD.MM.YYYY HH:MM deadline preservation in Europe/Istanbul (+03:00). NEVER normalizes 17:00 -> 23:59.
- Honest scanned-PDF policy: if no extractable text layer (fonts=0 / empty text), marks
  pdf_text_extractable=False, ocr_required=True, kpss_status="UNKNOWN", status="REVIEW_REQUIRED".
  NEVER hallucinates requirements, NEVER calls paid OCR/AI APIs.
- Safe deduplication: NEVER collapses distinct documents that share only (employer, deadline).
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import hashlib
import html as htmllib
import http.cookiejar
from html.parser import HTMLParser
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

KURUM_DISI_ROOT_URL = "https://iskur.gov.tr/ilanlar/kurumdisi-kamu-isci-alim-ilanlari/"
ALLOWED_HOSTS = frozenset({"iskur.gov.tr", "www.iskur.gov.tr"})
ISTANBUL_OFFSET = "+03:00"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; LiyakatMonitor/5.7.1; "
    "+https://github.com/mabilgin16/liyakat-monitor)"
)


def tr_lower(value: str) -> str:
    return value.replace("İ", "i").replace("I", "ı").lower()


def tr_normalize(value: str) -> str:
    s = tr_lower(value or "")
    table = str.maketrans({"ç": "c", "ğ": "g", "ı": "i", "ö": "o", "ş": "s", "ü": "u"})
    s = s.translate(table)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def canonical_iskur_url(raw_href: str, base_url: str = "https://iskur.gov.tr") -> str | None:
    if not raw_href:
        return None
    unescaped = htmllib.unescape(raw_href.strip())
    joined = urllib.parse.urljoin(base_url, unescaped)
    try:
        parts = urllib.parse.urlsplit(joined)
    except ValueError:
        return None
    if (parts.scheme.lower() != "https" or parts.hostname not in ALLOWED_HOSTS
            or parts.username is not None or parts.password is not None or parts.netloc.lower() not in {parts.hostname, parts.hostname + ":443"}):
        return None
    safe_path = urllib.parse.quote(urllib.parse.unquote(parts.path), safe="/%:@!$&'()*+,;=-._~")
    safe_query = urllib.parse.urlencode(
        urllib.parse.parse_qsl(parts.query, keep_blank_values=True),
        doseq=True,
    )
    return urllib.parse.urlunsplit(("https", parts.hostname.lower(), safe_path, safe_query, ""))


def extract_media_id(url: str | None) -> str | None:
    if not url:
        return None
    m = re.search(r"/medya/([a-z0-9_-]+)/", url, re.I)
    return m.group(1).lower() if m else None


def parse_turkish_deadline(raw_text: str) -> dict[str, Any]:
    """
    Extracts exact DD.MM.YYYY HH:MM (or DD.MM.YYYY if time absent) in Europe/Istanbul (+03:00).
    NEVER normalizes an explicit HH:MM (such as 17:00) to 23:59.
    """
    cleaned = re.sub(r"\s+", " ", htmllib.unescape(raw_text or "")).strip()
    m_dt = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2})\b", cleaned)
    if m_dt:
        d, mo, y, h, mi = (int(x) for x in m_dt.groups())
        try:
            dt = datetime(y, mo, d, h, mi)
            return {
                "raw_deadline_text": cleaned,
                "deadline_date_iso": f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}",
                "deadline_time_local": f"{dt.hour:02d}:{dt.minute:02d}",
                "deadline_iso": f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}T{dt.hour:02d}:{dt.minute:02d}:00{ISTANBUL_OFFSET}",
                "timezone": "Europe/Istanbul",
                "has_verified_deadline_time": True,
            }
        except ValueError:
            pass
    m_d = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", cleaned)
    if m_d:
        d, mo, y = (int(x) for x in m_d.groups())
        try:
            dt = datetime(y, mo, d)
            return {
                "raw_deadline_text": cleaned,
                "deadline_date_iso": f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}",
                "deadline_time_local": None,
                "deadline_iso": None,
                "timezone": "Europe/Istanbul",
                "has_verified_deadline_time": False,
            }
        except ValueError:
            pass
    return {
        "raw_deadline_text": cleaned,
        "deadline_date_iso": None,
        "deadline_time_local": None,
        "deadline_iso": None,
        "timezone": "Europe/Istanbul",
        "has_verified_deadline_time": False,
    }


def classify_employer_and_category(title: str, body_text: str = "", source_kind: str = "kurum_disi") -> dict[str, Any]:
    """Deterministically classifies employer/institution type without overclaiming."""
    combined = f"{title} {body_text[:4000]}"
    norm = tr_normalize(combined)
    tags: list[str] = []

    if source_kind == "kamu_memur":
        tags.append("ISKUR_KAMU_MEMUR")
        institution_type = "PUBLIC_INSTITUTION"
        employment_type = "CIVIL_SERVANT_OR_CONTRACTED"
        category = "MEMUR_ALIMI"
        recruitment_method = "PUBLIC_ANNOUNCEMENT"
    else:
        tags.append("KURUM_DISI_KAMU_ISCI")
        if "sosyal yardimlasma" in norm or re.search(r"\bsydv\b", norm):
            institution_type = "SYDV"
            tags.append("SYDV_FOUNDATION")
            employment_type = "PUBLIC_WORKER"
            category = "ISCI_ALIMI"
            recruitment_method = "DIRECT_EMPLOYER"
        elif any(k in norm for k in ("belediye", "personel hizmetleri", "personel a s", "ltd sti", "ltd.sti", "a s", "istirak", "belbir", "belper", "izel")):
            if any(k in norm for k in ("ltd", "sti", "personel hizmetleri", "sirket", "a s", "as ", "istirak")):
                institution_type = "MUNICIPAL_COMPANY"
                tags.append("MUNICIPAL_COMPANY_WORKER")
                employment_type = "MUNICIPAL_COMPANY_WORKER"
                category = "BELEDIYE_SIRKETI"
                recruitment_method = "MUNICIPAL_COMPANY"
            else:
                institution_type = "MUNICIPALITY"
                tags.append("MUNICIPAL_WORKER")
                employment_type = "PUBLIC_WORKER"
                category = "BELEDIYE_ALIMI"
                recruitment_method = "DIRECT_EMPLOYER"
        elif "universite" in norm:
            institution_type = "UNIVERSITY"
            tags.append("UNIVERSITY_WORKER")
            employment_type = "PUBLIC_WORKER"
            category = "ISCI_ALIMI"
            recruitment_method = "DIRECT_EMPLOYER"
        elif "hastane" in norm or "saglik" in norm:
            institution_type = "PUBLIC_HOSPITAL"
            tags.append("HOSPITAL_WORKER")
            employment_type = "PUBLIC_WORKER"
            category = "ISCI_ALIMI"
            recruitment_method = "DIRECT_EMPLOYER"
        else:
            institution_type = "PUBLIC_ENTITY"
            employment_type = "PUBLIC_WORKER"
            category = "ISCI_ALIMI"
            recruitment_method = "DIRECT_EMPLOYER"

    if re.search(r"\btyp\b", norm) or "toplum yararina" in norm:
        tags.append("TYP_PROGRAM")
    if re.search(r"\biup\b", norm) or "isgucu uyum" in norm:
        tags.append("IUP_PROGRAM")

    # Never assume permanent vs temporary or KPSS-free without evidence!
    if "surekli isci" in norm or "daimi isci" in norm:
        tags.append("PERMANENT_WORKER_EVIDENCED")
        if source_kind != "kamu_memur" and institution_type != "MUNICIPAL_COMPANY":
            employment_type = "PUBLIC_PERMANENT_WORKER"
    elif "gecici isci" in norm or "mevsimlik isci" in norm:
        tags.append("TEMPORARY_WORKER_EVIDENCED")
        if source_kind != "kamu_memur" and institution_type != "MUNICIPAL_COMPANY":
            employment_type = "PUBLIC_TEMPORARY_WORKER"

    return {
        "institution_type": institution_type,
        "employment_type": employment_type,
        "category": category,
        "recruitment_method": recruitment_method,
        "subcategory_tags": tags,
        "is_typ_or_iup": ("TYP_PROGRAM" in tags or "IUP_PROGRAM" in tags),
    }


def extract_evidence_from_text(text: str) -> dict[str, Any]:
    """Extracts ONLY clearly evidenced requirements from extracted PDF text; never guesses."""
    norm = tr_normalize(text)
    if not norm or len(norm) < 40:
        return {
            "kpss_status": "UNKNOWN",
            "required_kpss_score_types": [],
            "education_levels": [],
            "vacancy_count": None,
            "application_methods": [],
            "application_emails": [],
            "residence_requirement_evidenced": False,
            "requires_drivers_license": False,
            "requires_security_card": False,
            "experience_required_evidenced": False,
            "age_limit_text": None,
            "evidence_confidence": "NONE",
        }

    # KPSS status — explicit only
    kpss_types: list[str] = []
    for pt in ("p3", "p93", "p94", "p1", "p2"):
        if re.search(rf"\bkpss\s*{pt}\b|\b{pt}\b(?=\s*puan)", norm):
            kpss_types.append(pt.upper())

    if "kpss sarti aranmamaktadir" in norm or "kpss sarti yoktur" in norm or "kpsssiz" in norm:
        kpss_status = "EXPLICITLY_NOT_REQUIRED"
    elif kpss_types or "kpss" in norm:
        kpss_status = "REQUIRED"
    else:
        kpss_status = "UNKNOWN"

    # Education levels — explicit mentions only
    edu_levels: list[str] = []
    if any(k in norm for k in ("ilkogretim", "ilkokul", "ortaokul")):
        edu_levels.append("ILKOGRETIM")
    if any(k in norm for k in ("lise", "ortaogretim", "meslek lisesi")):
        edu_levels.append("ORTAOGRETIM")
    if "onlisans" in norm or "on lisans" in norm:
        edu_levels.append("ONLISANS")
    if re.search(r"\blisans\b", norm) and "on lisans" not in norm:
        edu_levels.append("LISANS")

    # Vacancy count (only explicit "N kişi", "alim sayisi: N", "kontenjan: N")
    vacancy_count: int | None = None
    vm = re.search(r"(?:kisi sayisi|alinacak personel sayisi|alim sayisi|kontenjan|toplam)\s*[:\-]?\s*(\d{1,4})\b", norm)
    if vm:
        val = int(vm.group(1))
        if 1 <= val <= 5000:
            vacancy_count = val

    # Application method
    app_methods: list[str] = []
    if "sahsen" in norm or "elden" in norm:
        app_methods.append("IN_PERSON")
    if "e posta" in norm or "eposta" in norm or "@" in text:
        app_methods.append("EMAIL")
    if "posta yoluyla" in norm or "kargo" in norm:
        app_methods.append("POSTAL")
    if "internet" in norm or "cevrim ici" in norm or "online" in norm:
        app_methods.append("ONLINE")

    emails = sorted(set(re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)))[:5]

    age_match = re.search(r"(\d{2}\s*(?:yasini\s*doldurmamis|yas\s*ustu|yas\s*alti|ile\s*\d{2}\s*yas))", norm)

    return {
        "kpss_status": kpss_status,
        "required_kpss_score_types": sorted(set(kpss_types)),
        "education_levels": edu_levels,
        "vacancy_count": vacancy_count,
        "application_methods": app_methods,
        "application_emails": emails,
        "residence_requirement_evidenced": any(k in norm for k in ("ikamet", "oturan", "ilce sinirlari")),
        "requires_drivers_license": any(k in norm for k in ("surucu belgesi", "ehliyet")),
        "requires_security_card": "ozel guvenlik" in norm or "5188" in norm,
        "experience_required_evidenced": any(k in norm for k in ("deneyim", "tecrube")),
        "age_limit_text": age_match.group(1) if age_match else None,
        "evidence_confidence": "TEXT_EXTRACTED",
    }


def inspect_pdf_bytes(data: bytes, use_ghostscript: bool = True) -> dict[str, Any]:
    """
    Inspects PDF metadata, calculates SHA-256, checks whether it contains a text layer,
    and runs local zero-cost Ghostscript txtwrite extraction when available.
    """
    sha256 = hashlib.sha256(data).hexdigest()
    is_pdf_header = data[:5] == b"%PDF-"
    page_count = len(re.findall(rb"/Type\s*/Page\b", data))
    image_count = len(re.findall(rb"/Subtype\s*/Image\b", data))
    font_count = len(re.findall(rb"/Type\s*/Font\b", data))
    prod_m = re.findall(rb"/Producer\s*\(([^)]{0,80})\)", data)
    creat_m = re.findall(rb"/Creator\s*\(([^)]{0,80})\)", data)

    extracted_text = ""
    extractor_used = "none"
    gs_error: str | None = None

    if is_pdf_header and use_ghostscript and font_count > 0:
        with tempfile.TemporaryDirectory() as td:
            in_path = os.path.join(td, "doc.pdf")
            out_path = os.path.join(td, "out.txt")
            with open(in_path, "wb") as f:
                f.write(data)
            try:
                res = subprocess.run(
                    ["gs", "-q", "-dSAFER", "-dNOPAUSE", "-dBATCH", "-sDEVICE=txtwrite", f"-sOutputFile={out_path}", in_path],
                    capture_output=True,
                    text=True,
                    timeout=25,
                )
                extractor_used = "ghostscript-txtwrite"
                if res.returncode == 0 and os.path.exists(out_path):
                    extracted_text = open(out_path, encoding="utf-8", errors="replace").read().strip()
                else:
                    gs_error = (res.stderr or f"rc={res.returncode}")[:200]
            except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
                extractor_used = "ghostscript-unavailable"
                gs_error = str(exc)[:200]
    elif is_pdf_header and font_count == 0:
        extractor_used = "skipped_no_font_objects_scanned_pdf"

    has_text = len(re.sub(r"\s+", "", extracted_text)) >= 30
    return {
        "is_valid_pdf": is_pdf_header,
        "byte_size": len(data),
        "sha256": sha256,
        "page_count": page_count,
        "image_count": image_count,
        "font_count": font_count,
        "producer": prod_m[0].decode("latin-1", "replace").strip() if prod_m else None,
        "creator": creat_m[0].decode("latin-1", "replace").strip() if creat_m else None,
        "extractor_used": extractor_used,
        "extractor_error": gs_error,
        "pdf_text_extractable": has_text,
        "ocr_required": bool(is_pdf_header and not has_text and image_count > 0),
        "extracted_text": extracted_text[:20000],
        "extracted_fields": extract_evidence_from_text(extracted_text),
    }


# Plate-number catalogue is an accounting frame, not evidence that a province is empty.
PROVINCE_NAMES = dict(enumerate((
    "Adana|Adıyaman|Afyonkarahisar|Ağrı|Amasya|Ankara|Antalya|Artvin|Aydın|Balıkesir|Bilecik|Bingöl|Bitlis|Bolu|Burdur|Bursa|"
    "Çanakkale|Çankırı|Çorum|Denizli|Diyarbakır|Edirne|Elazığ|Erzincan|Erzurum|Eskişehir|Gaziantep|Giresun|Gümüşhane|Hakkari|"
    "Hatay|Isparta|Mersin|İstanbul|İzmir|Kars|Kastamonu|Kayseri|Kırklareli|Kırşehir|Kocaeli|Konya|Kütahya|Malatya|Manisa|"
    "Kahramanmaraş|Mardin|Muğla|Muş|Nevşehir|Niğde|Ordu|Rize|Sakarya|Samsun|Siirt|Sinop|Sivas|Tekirdağ|Tokat|Trabzon|"
    "Tunceli|Şanlıurfa|Uşak|Van|Yozgat|Zonguldak|Aksaray|Bayburt|Karaman|Kırıkkale|Batman|Şırnak|Bartın|Ardahan|Iğdır|"
    "Yalova|Karabük|Kilis|Osmaniye|Düzce").split("|"), 1))
PROVINCE_NAME_ALIASES = {3: {"afyon"}, 33: {"icel"}, 46: {"maras"}, 63: {"urfa"}}


def _response_rejected(html):
    return bool(re.search(r"requested URL was rejected|<title>\s*(?:request rejected|access denied)\s*</title>", html[:12000], re.I))


class _ProvinceMapParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.groups = []

    def handle_starttag(self, tag, attrs):
        if tag == "g":
            a = dict(attrs)
            if "data-plakakodu" in a:
                self.groups.append(a)


def discover_provinces_from_root_html(root_html: str, base_url: str = KURUM_DISI_ROOT_URL) -> list[dict[str, Any]]:
    """Read map identity separately from count; missing/invalid count is UNKNOWN."""
    parser = _ProvinceMapParser()
    parser.feed(root_html)
    by_plate = {}
    conflicts = set()
    for a in parser.groups:
        raw = (a.get("data-plakakodu") or "").strip()
        if not re.fullmatch(r"[0-9]{1,2}", raw):
            continue
        plate = int(raw)
        name = (a.get("data-iladi") or "").strip()
        slug = (a.get("id") or "").strip()
        if plate not in PROVINCE_NAMES:
            continue
        allowed_names = {tr_normalize(PROVINCE_NAMES[plate])} | PROVINCE_NAME_ALIASES.get(plate, set())
        if tr_normalize(name) not in allowed_names or not re.fullmatch(r"[\w-]{1,80}", slug):
            conflicts.add(plate)
            continue
        count_raw = (a.get("data-count") or "").strip()
        count = int(count_raw) if re.fullmatch(r"[0-9]{1,6}", count_raw) else None
        item = {
            "slug": slug, "plate_code": plate, "province_name": name,
            "advertised_count": count, "aria_label": a.get("aria-label") or "",
            "province_url": f"{base_url}?id={urllib.parse.quote(slug)}&il={urllib.parse.quote(name)}",
        }
        if plate in by_plate and by_plate[plate] != item:
            conflicts.add(plate)
        else:
            by_plate[plate] = item
    # A slug associated with more than one plate cannot establish child-page identity.
    slug_plates = {}
    for plate, item in by_plate.items():
        slug_plates.setdefault(item["slug"], []).append(plate)
    for plates in slug_plates.values():
        if len(plates) > 1:
            conflicts.update(plates)
    return [by_plate[i] for i in sorted(by_plate) if i not in conflicts]


def _province_coverage(statuses):
    counts = {}
    for v in statuses.values():
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    return {
        "provinces_total": len(PROVINCE_NAMES),
        "provinces_verified_active": counts.get("CHECKED_WITH_LISTINGS", 0),
        "provinces_verified_empty": counts.get("VERIFIED_EMPTY_FROM_MAP", 0) + counts.get("VERIFIED_EMPTY", 0),
        "provinces_partial": counts.get("COUNT_MISMATCH", 0) + counts.get("LISTINGS_FOUND_COUNT_UNKNOWN", 0),
        "provinces_unverified": counts.get("UNKNOWN_MAP_MISSING", 0) + counts.get("UNKNOWN_COUNT", 0) + counts.get("DEFERRED_BUDGET", 0),
        "provinces_unavailable": counts.get("FAILED", 0),
        "provinces_deferred": counts.get("DEFERRED_BUDGET", 0),
        "province_status_counts": counts,
    }


def _missing_provinces(provinces, status="UNKNOWN_MAP_MISSING"):
    present = {p["plate_code"] for p in provinces}
    return {f"plate-{i:02d}": {"plate_code": i, "province_name": name,
                             "advertised_count": None, "observed_rows": None, "status": status}
            for i, name in PROVINCE_NAMES.items() if i not in present}


class _ListingRowsParser(HTMLParser):
    """Only rows explicitly marked by İŞKUR's listing table, not arbitrary page links."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "tr":
            self.row = {"attrs": a, "cells": [], "links": []} if "data-has-file" in a else None
            self.cell = None
        elif self.row is not None:
            if tag == "td":
                self.cell = []
            elif tag == "a" and a.get("href"):
                self.row["links"].append(a["href"])
            elif tag == "br" and self.cell is not None:
                self.cell.append(" ")

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None and self.row is not None:
            self.row["cells"].append(re.sub(r"\s+", " ", "".join(self.cell)).strip())
            self.cell = None
        elif tag == "tr":
            if self.row is not None:
                self.rows.append(self.row)
            self.row = None
            self.cell = None


def _listing_pdf_url(href):
    safe = canonical_iskur_url(href or "")
    if safe:
        path = urllib.parse.urlsplit(safe).path.lower()
        if path.startswith("/medya/") and path.endswith(".pdf"):
            return safe
    return None


def parse_province_listing_rows(
    province_html: str,
    province: dict[str, Any],
    source_kind: str = "kurum_disi",
) -> tuple[list[dict[str, Any]], int]:
    """
    Parses listing table rows from a province page HTML.
    Returns (rows, no_file_row_count).
    """
    rows: list[dict[str, Any]] = []
    no_file_count = 0
    parser = _ListingRowsParser()
    parser.feed(province_html)
    for row in parser.rows:
        attrs = row["attrs"]
        if (attrs.get("data-has-file") or "").strip().lower() != "true":
            no_file_count += 1
            continue
        # Prefer explicit document URL; if absent, select a real official PDF link.
        explicit = attrs.get("data-file-url")
        doc_url = _listing_pdf_url(explicit) if explicit else next(
            (u for u in (_listing_pdf_url(h) for h in row["links"]) if u), None)
        if not doc_url:
            no_file_count += 1
            continue
        cells = row["cells"]
        # Clean empty cells while keeping meaningful deadline / title cells
        non_empty = [c for c in cells if c]
        deadline_raw = ""
        title_raw = ""
        for cell in non_empty:
            if not deadline_raw and re.search(r"\b\d{1,2}\.\d{1,2}\.\d{4}\b", cell):
                deadline_raw = cell
            elif not title_raw:
                title_raw = cell
        if not title_raw and non_empty:
            title_raw = non_empty[-1]
        if not deadline_raw and len(non_empty) >= 1:
            deadline_raw = non_empty[0]

        if not title_raw or title_raw == deadline_raw:
            no_file_count += 1
            continue
        deadline = parse_turkish_deadline(deadline_raw)
        media_id = extract_media_id(doc_url)
        row_fp = hashlib.sha256(
            f"{province['slug']}|{media_id or ''}|{doc_url or ''}|{title_raw}|{deadline['deadline_iso'] or deadline['deadline_date_iso'] or ''}".encode("utf-8")
        ).hexdigest()[:24]

        cls_meta = classify_employer_and_category(title_raw, source_kind=source_kind)
        rows.append({
            "row_id": f"iskur_{source_kind}_{province['slug']}_{media_id or row_fp[:12]}",
            "source_id": f"iskur_{source_kind}",
            "province_slug": province["slug"],
            "province_plate": province["plate_code"],
            "province_name": province["province_name"],
            "province_url": province["province_url"],
            "title": title_raw,
            "employer_raw": re.sub(r"\s+\d{1,2}\.\d{1,2}\.\d{4}.*$", "", title_raw).strip(),
            "document_url": doc_url,
            "media_id": media_id,
            "row_fingerprint": row_fp,
            "deadline": deadline,
            "classification": cls_meta,
            "pdf_analysis": None,
            "verification_status": "LISTING_FOUND_PDF_PENDING",
        })
    return rows, no_file_count


def deduplicate_announcements(
    items: list[dict[str, Any]],
    previous_by_url: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Safe deduplication:
    - Merges ONLY when canonical document URL matches, media ID matches, or PDF SHA-256 matches.
    - NEVER merges solely by (employer, deadline)! Two distinct PDFs from the same employer
      with the same deadline (e.g., Bursa İnegöl 17-page vs 9-page) remain SEPARATE announcements.
    Returns (unique_items, duplicates_merged, amendments_detected).
    """
    seen_urls: dict[str, dict[str, Any]] = {}
    seen_shas: dict[str, dict[str, Any]] = {}
    unique: list[dict[str, Any]] = []
    merged: list[dict[str, Any]] = []
    amendments: list[dict[str, Any]] = []
    prev_map = previous_by_url or {}

    for item in items:
        url = (item.get("document_url") or "").strip()
        pdf_info = item.get("pdf_analysis") or {}
        sha = pdf_info.get("sha256")

        if url and url in seen_urls:
            merged.append({"reason": "SAME_CANONICAL_URL", "kept": seen_urls[url]["row_id"], "dropped": item["row_id"]})
            continue
        if sha and sha in seen_shas:
            merged.append({"reason": "SAME_PDF_SHA256", "kept": seen_shas[sha]["row_id"], "dropped": item["row_id"], "sha256": sha})
            continue

        if url and url in prev_map:
            old_sha = (prev_map[url].get("pdf_analysis") or {}).get("sha256")
            if sha and old_sha and sha != old_sha:
                item["amendment_detected"] = True
                amendments.append({
                    "document_url": url,
                    "row_id": item.get("row_id"),
                    "previous_sha256": old_sha,
                    "new_sha256": sha,
                })

        if url:
            seen_urls[url] = item
        if sha:
            seen_shas[sha] = item
        unique.append(item)

    return unique, merged, amendments


class SafeIskurRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if canonical_iskur_url(newurl, req.full_url) is None:
            raise urllib.error.URLError("DISALLOWED_REDIRECT")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class IskurHttpClient:
    """Polite HTTPS client with cookie reuse, rate limiting, conditional headers, and retries."""

    def __init__(
        self,
        min_interval_seconds: float = 0.15,
        timeout_seconds: float = 20.0,
        max_retries: int = 2,
        user_agent: str = DEFAULT_USER_AGENT,
        deadline: float | None = None,
        opener=None,
    ) -> None:
        self.min_interval = min_interval_seconds
        self.timeout = timeout_seconds
        self.max_retries = max_retries
        self.user_agent = user_agent
        self._lock = threading.Lock()
        self._last_request_ts = 0.0
        self.request_count = 0
        self.bytes_downloaded = 0
        self.cache_hits_304 = 0
        self.cj = http.cookiejar.CookieJar()
        self.opener = opener or urllib.request.build_opener(SafeIskurRedirect(), urllib.request.HTTPCookieProcessor(self.cj))
        self.deadline = deadline

    def _throttle(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self.min_interval - (now - self._last_request_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_request_ts = time.monotonic()

    def fetch(
        self,
        url: str,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> dict[str, Any]:
        safe = canonical_iskur_url(url)
        if not safe:
            return {"ok": False, "status": 0, "error": f"BLOCKED_DISALLOWED_URL:{url}", "url": url}

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/pdf,*/*;q=0.8",
            "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.5",
        }
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        last_err = ""
        for attempt in range(self.max_retries + 1):
            if self.deadline is not None and time.monotonic() >= self.deadline:
                return {"ok": False, "status": 0, "error": "RUN_BUDGET_EXHAUSTED"}
            self._throttle()
            if self.deadline is not None and time.monotonic() >= self.deadline:
                return {"ok": False, "status": 0, "error": "RUN_BUDGET_EXHAUSTED"}
            req = urllib.request.Request(safe, headers=headers)
            try:
                with (self.opener.open if hasattr(self.opener, "open") else self.opener)(
                    req, timeout=max(0.1, min(self.timeout, (self.deadline - time.monotonic()) if self.deadline is not None else self.timeout))
                ) as resp:
                    if canonical_iskur_url(resp.geturl()) is None:
                        return {"ok": False, "status": 0, "error": "DISALLOWED_FINAL_URL"}
                    limit = 25 * 1024 * 1024 if urllib.parse.urlsplit(safe).path.lower().endswith(".pdf") else 3 * 1024 * 1024
                    chunks = []
                    size = 0
                    while True:
                        if self.deadline is not None and time.monotonic() >= self.deadline:
                            return {"ok": False, "status": 0, "error": "RUN_BUDGET_EXHAUSTED", "attempted": True}
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > limit:
                            return {"ok": False, "status": 0, "error": "RESPONSE_TOO_LARGE"}
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    info = resp.info()
                    with self._lock:
                        self.request_count += 1
                        self.bytes_downloaded += len(data)
                    return {
                        "ok": True,
                        "status": resp.status,
                        "not_modified": False,
                        "url": safe,
                        "final_url": resp.geturl(),
                        "data": data,
                        "etag": info.get("ETag"),
                        "last_modified": info.get("Last-Modified"),
                        "content_type": info.get("Content-Type"),
                    }
            except urllib.error.HTTPError as exc:
                with self._lock:
                    self.request_count += 1
                if exc.code == 304:
                    with self._lock:
                        self.cache_hits_304 += 1
                    return {
                        "ok": True,
                        "status": 304,
                        "not_modified": True,
                        "url": safe,
                        "data": b"",
                        "etag": etag,
                        "last_modified": last_modified,
                    }
                last_err = f"HTTP_{exc.code}"
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                return {"ok": False, "status": exc.code, "error": last_err, "url": safe}
            except Exception as exc:  # noqa: BLE001
                last_err = type(exc).__name__
                if attempt < self.max_retries:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                return {"ok": False, "status": 0, "error": last_err, "url": safe}
        return {"ok": False, "status": 0, "error": last_err or "UNKNOWN", "url": safe}


def collect_iskur_portal(
    root_url: str = KURUM_DISI_ROOT_URL,
    source_kind: str = "kurum_disi",
    fetch_all_empty_provinces: bool = False,
    fetch_pdfs: bool = True,
    max_pdfs: int = 200,
    max_workers: int = 3,
    min_interval_seconds: float = 0.12,
    previous_state: dict[str, Any] | None = None,
    client: IskurHttpClient | None = None,
    require_complete_map: bool = False,
) -> dict[str, Any]:
    """
    Executes a full nationwide scan of an İŞKUR 81-province SVG map portal.
    Distinguishes verified-empty provinces from failed/incomplete provinces; never discards valid partial listings.
    Preserves previous_state records for any province whose fetch fails.
    """
    started = time.monotonic()
    client = client or IskurHttpClient(min_interval_seconds=min_interval_seconds)
    prev = previous_state or {}
    prev_by_url: dict[str, dict[str, Any]] = prev.get("items_by_url", {})
    pdf_cache: dict[str, dict[str, Any]] = prev.get("pdf_cache_by_url", {})

    root_resp = client.fetch(root_url)
    if not root_resp["ok"] or root_resp.get("not_modified"):
        statuses = _missing_provinces([], "FAILED")
        return {
            "ok": False,
            "source_kind": source_kind,
            "root_url": root_url,
            "error": root_resp.get("error"),
            "root_http_status": root_resp.get("status"),
            "preserved_previous_items": list(prev_by_url.values()),
            "provinces_discovered": 0, "province_statuses": statuses,
            **_province_coverage(statuses), "complete": False, "items": [],
        }

    root_html = root_resp["data"].decode("utf-8", errors="replace")
    if _response_rejected(root_html):
        statuses = _missing_provinces([], "FAILED")
        return {"ok": False, "complete": False, "source_kind": source_kind,
                "root_http_status": root_resp.get("status"), "error": "ROOT_RESPONSE_REJECTED",
                "provinces_discovered": 0, "province_statuses": statuses,
                **_province_coverage(statuses), "preserved_previous_items": list(prev_by_url.values()), "items": []}
    provinces = discover_provinces_from_root_html(root_html, base_url=root_url)
    root_etag = root_resp.get("etag")
    root_last_mod = root_resp.get("last_modified")

    # Fetch advertised listings first. Missing counts are not zero; inspect only URLs derived
    # from the actual map. An absent map group is UNKNOWN, never a guessed empty province.
    active = [p for p in provinces if (p["advertised_count"] or 0) > 0]
    unknown = [p for p in provinces if p["advertised_count"] is None]
    empty = [p for p in provinces if p["advertised_count"] == 0 and fetch_all_empty_provinces]
    schedule = prev.get("province_schedule") or {}
    def ordered(group):
        return sorted(group, key=lambda p: (
            schedule.get(f'plate-{p["plate_code"]:02d}', {}).get("last_attempt") or "",
            p["plate_code"]))
    # Reserve every fourth slot for unknown counts; oldest actual attempts rotate
    # across runs, including after a failed request. Deferred work retains age.
    active, unknown, empty = ordered(active), ordered(unknown), ordered(empty)
    targets = []
    while active or unknown:
        targets.extend(active[:3])
        active = active[3:]
        if unknown:
            targets.append(unknown.pop(0))
    targets.extend(empty)
    province_statuses: dict[str, dict[str, Any]] = _missing_provinces(provinces)
    for prov in province_statuses.values():
        prov["reason"] = "MAP_ENTRY_MISSING_OR_INVALID"
    if not provinces:
        return {"ok": False, "complete": False, "source_kind": source_kind, "root_http_status": root_resp.get("status"),
                "error": "PROVINCE_MAP_NOT_RECOGNIZED", "provinces_discovered": 0,
                "province_statuses": province_statuses, **_province_coverage(province_statuses),
                "preserved_previous_items": list(prev_by_url.values()), "items": []}
    all_rows: list[dict[str, Any]] = []
    failed_provinces: list[str] = []
    count_mismatches: list[dict[str, Any]] = []

    for p in provinces:
        if p["advertised_count"] == 0 and not fetch_all_empty_provinces:
            province_statuses[f'plate-{p["plate_code"]:02d}'] = {
                "slug": p["slug"],
                "plate_code": p["plate_code"],
                "province_name": p["province_name"],
                "advertised_count": 0,
                "observed_rows": 0,
                "status": "VERIFIED_EMPTY_FROM_MAP",
                "count_evidence": "ROOT_MAP",
            }

    def _fetch_province(prov: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], int]:
        resp = client.fetch(prov["province_url"])
        if not resp["ok"] or resp.get("not_modified"):
            return prov, {**resp, "ok": False}, [], 0
        final = urllib.parse.urlsplit(resp.get("final_url") or prov["province_url"])
        expected = urllib.parse.urlsplit(prov["province_url"])
        if (final.path.rstrip("/") != expected.path.rstrip("/") or
                dict(urllib.parse.parse_qsl(final.query)) != dict(urllib.parse.parse_qsl(expected.query))):
            return prov, {**resp, "ok": False, "error": "PROVINCE_REDIRECT_MISMATCH"}, [], 0
        phtml = resp["data"].decode("utf-8", errors="replace")
        # HTTP 200 can be a rejected/challenge page. Do not treat it as an empty listing.
        if _response_rejected(phtml):
            return prov, {**resp, "ok": False, "error": "PROVINCE_RESPONSE_REJECTED"}, [], 0
        rows, no_file = parse_province_listing_rows(phtml, prov, source_kind=source_kind)
        # A province page may include a fresh copy of the same official map.
        # Only its matching plate+slug and explicit count may establish missing count evidence.
        child_count = None
        if prov["advertised_count"] is None:
            child_map = discover_provinces_from_root_html(phtml, base_url=root_url)
            child_count = next((p["advertised_count"] for p in child_map
                                if p["plate_code"] == prov["plate_code"] and p["slug"] == prov["slug"]), None)
        return prov, {**resp, "child_map_count": child_count}, rows, no_file

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(max_workers, 6))) as pool:
        for prov, resp, rows, no_file in pool.map(_fetch_province, targets):
            if not resp["ok"]:
                deferred = resp.get("error") == "RUN_BUDGET_EXHAUSTED" and not resp.get("attempted")
                if not deferred:
                    failed_provinces.append(prov["slug"])
                province_statuses[f'plate-{prov["plate_code"]:02d}'] = {
                    "slug": prov["slug"],
                    "plate_code": prov["plate_code"],
                    "province_name": prov["province_name"],
                    "advertised_count": prov["advertised_count"],
                    "observed_rows": None,
                    "status": "DEFERRED_BUDGET" if deferred else "FAILED",
                    "error": resp.get("error"),
                    "http_status": resp.get("status"),
                }
                # Preserve previous records on failure!
                preserved = [v for v in prev_by_url.values() if v.get("province_slug") == prov["slug"]]
                all_rows.extend(preserved)
                continue

            fp = hashlib.sha256(
                "|".join(sorted(r["row_fingerprint"] for r in rows)).encode("utf-8")
            ).hexdigest()[:16]
            observed = len({r["document_url"].replace("https://www.iskur.gov.tr/", "https://iskur.gov.tr/") for r in rows})
            expected_count = prov["advertised_count"]
            count_evidence = "ROOT_MAP" if expected_count is not None else None
            if expected_count is None and resp.get("child_map_count") is not None:
                expected_count = resp["child_map_count"]
                count_evidence = "CHILD_MAP"
            if expected_count is not None and (observed != expected_count or no_file):
                count_mismatches.append({
                    "province": prov["slug"],
                    "advertised_count": expected_count,
                    "count_evidence": count_evidence,
                    "observed_file_rows": observed,
                    "observed_no_file_rows": no_file,
                })
            if expected_count is None:
                status_label = "LISTINGS_FOUND_COUNT_UNKNOWN" if observed else "UNKNOWN_COUNT"
            elif observed != expected_count or no_file:
                status_label = "COUNT_MISMATCH"
            else:
                status_label = "CHECKED_WITH_LISTINGS" if observed > 0 else "VERIFIED_EMPTY"
            province_statuses[f'plate-{prov["plate_code"]:02d}'] = {
                "slug": prov["slug"],
                "plate_code": prov["plate_code"],
                "province_name": prov["province_name"],
                "advertised_count": prov["advertised_count"],
                "expected_count": expected_count,
                "count_evidence": count_evidence,
                "observed_rows": observed,
                "observed_no_file_rows": no_file,
                "listing_fingerprint": fp,
                "status": status_label,
                "http_status": resp.get("status"),
            }
            all_rows.extend(rows)

    # Fetch PDFs bounded by max_pdfs with ETag/Last-Modified caching
    pdf_retrieved = 0
    pdf_text_extracted = 0
    pdf_ocr_required = 0
    pdf_failed = 0
    pdf_304 = 0
    if fetch_pdfs:
        pdf_targets = [r for r in all_rows if r.get("document_url") and r["document_url"].lower().endswith(".pdf")][:max_pdfs]

        def _fetch_pdf(row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            url = row["document_url"]
            cached = pdf_cache.get(url) or {}
            resp = client.fetch(url, etag=cached.get("etag"), last_modified=cached.get("last_modified"))
            if not resp["ok"]:
                return row, {"ok": False, "error": resp.get("error"), "status": resp.get("status")}
            if resp.get("not_modified") and cached.get("analysis"):
                return row, {"ok": True, "not_modified": True, "analysis": cached["analysis"], "etag": resp.get("etag"), "last_modified": resp.get("last_modified")}
            analysis = inspect_pdf_bytes(resp["data"], use_ghostscript=True)
            analysis["http_status"] = resp.get("status")
            analysis["etag"] = resp.get("etag")
            analysis["last_modified"] = resp.get("last_modified")
            return row, {"ok": True, "not_modified": False, "analysis": analysis}

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(max_workers, 4))) as pool:
            for row, pres in pool.map(_fetch_pdf, pdf_targets):
                if not pres["ok"]:
                    pdf_failed += 1
                    row["pdf_error"] = pres.get("error")
                    row["verification_status"] = "PDF_FETCH_FAILED_REVIEW_REQUIRED"
                    row["kpss_status"] = "UNKNOWN"
                    continue
                if pres.get("not_modified"):
                    pdf_304 += 1
                else:
                    pdf_retrieved += 1
                analysis = pres["analysis"]
                # Do NOT persist full huge extracted text in summary snapshot
                row["pdf_analysis"] = {k: v for k, v in analysis.items() if k != "extracted_text"}
                pdf_cache[row["document_url"]] = {
                    "etag": analysis.get("etag"),
                    "last_modified": analysis.get("last_modified"),
                    "analysis": row["pdf_analysis"],
                }
                if analysis.get("pdf_text_extractable"):
                    pdf_text_extracted += 1
                    row["kpss_status"] = analysis["extracted_fields"]["kpss_status"]
                    row["verification_status"] = "PDF_TEXT_EXTRACTED"
                else:
                    pdf_ocr_required += 1
                    row["kpss_status"] = "UNKNOWN"
                    row["verification_status"] = "REVIEW_REQUIRED"
                    row["review_note_tr"] = "Taranmış PDF — metin katmanı yok; resmî ilan belgesi incelenmeli."

    unique_items, duplicates_merged, amendments = deduplicate_announcements(all_rows, previous_by_url=prev_by_url)
    elapsed = round(time.monotonic() - started, 2)

    coverage = _province_coverage(province_statuses)
    complete = (coverage["provinces_verified_active"] + coverage["provinces_verified_empty"] == 81)
    return {
        "ok": True,
        "complete": complete,
        "error": None if complete else "PARTIAL_PROVINCE_COVERAGE",
        **coverage,
        "source_kind": source_kind,
        "root_url": root_url,
        "root_http_status": root_resp.get("status"),
        "root_etag": root_etag,
        "root_last_modified": root_last_mod,
        "provinces_discovered": len(provinces),
        "provinces_advertised_active": sum(1 for p in provinces if (p["advertised_count"] or 0) > 0),
        "provinces_checked_http": sum(v.get("http_status") is not None and v.get("http_status") != 0 for v in province_statuses.values()),
        "provinces_targeted": len(targets),
        "provinces_failed": failed_provinces,
        "advertised_total_listings": sum(p["advertised_count"] or 0 for p in provinces),
        "advertised_total_is_complete": len(provinces) == 81 and all(p["advertised_count"] is not None for p in provinces),
        "raw_listing_rows_parsed": len(all_rows),
        "unique_announcements": len(unique_items),
        "duplicates_merged": duplicates_merged,
        "amendments_detected": amendments,
        "count_mismatches": count_mismatches,
        "pdfs_retrieved": pdf_retrieved,
        "pdfs_304_not_modified": pdf_304,
        "pdfs_text_extracted": pdf_text_extracted,
        "pdfs_ocr_required": pdf_ocr_required,
        "pdfs_failed": pdf_failed,
        "total_http_requests": client.request_count,
        "total_bytes_downloaded": client.bytes_downloaded,
        "elapsed_seconds": elapsed,
        "province_statuses": province_statuses,
        "items": unique_items,
    }


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Nationwide 81-province İŞKUR adapter (Stage 5.7.1)")
    ap.add_argument("--fetch-all-empty", action="store_true")
    ap.add_argument("--no-pdfs", action="store_true")
    ap.add_argument("--max-pdfs", type=int, default=200)
    ap.add_argument("--output", type=str, default="")
    args = ap.parse_args()

    result = collect_iskur_portal(
        root_url=KURUM_DISI_ROOT_URL,
        source_kind="kurum_disi",
        fetch_all_empty_provinces=args.fetch_all_empty,
        fetch_pdfs=not args.no_pdfs,
        max_pdfs=args.max_pdfs,
    )
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(payload)
    else:
        print(payload[:4000])
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
