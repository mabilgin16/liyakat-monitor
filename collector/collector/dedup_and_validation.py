"""Yinelenen tespit, doğrulama, karantina ve revizyon izleme motoru."""

from __future__ import annotations

import hashlib
import re
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .models import ParsedPosition
from .security import sanitize_text

# İzleme parametreleri (UTM, reklam, oturum, vb.) kanonik URL kimliğinden çıkarılır
_TRACKING_PARAM_PREFIXES = ("utm_", "fbclid", "gclid", "mc_", "_ga", "ref", "source")

# Doğrulanmış kaynak takma adları (ör. osym_amendments ile osym aynı kurum akışıdır)
SOURCE_ALIAS_MAP = {
    "osym_amendments": "osym",
    "osym_catalog": "osym",
    "osym_historical_results": "osym",
}


def canonical_source_id(source_id: str | None) -> str:
    sid = (source_id or "unknown").strip().lower()
    return SOURCE_ALIAS_MAP.get(sid, sid)


def normalize_canonical_url(raw_url: str | None) -> str:
    """URL'yi küçük host, fragmentsiz, tracking parametresiz ve standart eğik çizgiyle normalleştirir."""
    if not raw_url:
        return ""
    raw = raw_url.strip()
    try:
        parsed = urlparse(raw)
    except Exception:
        return raw
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    port = f":{parsed.port}" if parsed.port and not ((scheme == "https" and parsed.port == 443) or (scheme == "http" and parsed.port == 80)) else ""
    path = re.sub(r"/{2,}", "/", parsed.path or "/").rstrip("/") or "/"
    filtered_q = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not any(k.lower().startswith(p) for p in _TRACKING_PARAM_PREFIXES)
    ]
    filtered_q.sort()
    query = urlencode(filtered_q)
    return urlunparse((scheme, f"{host}{port}", path, "", query, ""))


def content_fingerprint(*parts: str | None) -> str:
    joined = "|".join(sanitize_text(p).lower() for p in parts if p)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:24]


def canonical_recruitment_key(ann: dict) -> str:
    """
    Kararlı kanonik alım kimliği (kurum + resmî ref/dönem + istihdam türü + URL veya başlık/tarih özeti).
    Benzer başlıklı fakat farklı kampanyaları (farklı URL/dönem/başvuru dönemi/referans no) ASLA birleştirmez.
    """
    inst = sanitize_text(ann.get("official_institution") or ann.get("officialInstitution") or "").lower()
    title = sanitize_text(ann.get("title") or "").lower()
    ref_no = sanitize_text(ann.get("official_reference_number") or ann.get("officialReferenceNumber") or "").lower()
    doc_id = sanitize_text(ann.get("official_document_id") or ann.get("officialDocumentId") or "").lower()
    emp_type = sanitize_text(ann.get("employment_type") or ann.get("category") or "").lower()
    url_norm = normalize_canonical_url(ann.get("official_announcement_url") or ann.get("officialAnnouncementUrl"))
    pub_date = sanitize_text(ann.get("original_publication_date_iso") or ann.get("publication_date_iso") or ann.get("publicationDateIso") or "")
    app_start = sanitize_text(ann.get("application_start_date_iso") or ann.get("applicationStartDateIso") or "")
    app_end = sanitize_text(ann.get("application_deadline_iso") or ann.get("applicationDeadlineIso") or "")

    period_m = re.search(r"kpss[- ]?(20\d{2}\s*/\s*[12])", f"{title} {url_norm}", re.I)
    period = period_m.group(1).replace(" ", "") if period_m else ""

    if ref_no or doc_id:
        return content_fingerprint(inst, ref_no, doc_id, period, emp_type)
    if period and "osym" in canonical_source_id(ann.get("source_id") or ann.get("sourceId")):
        # ÖSYM aynı KPSS dönemi duyurularını tek kanonik kimlik altında toplar (farklı duyuru türünü korur!)
        ann_type = sanitize_text(ann.get("announcement_type") or ann.get("announcementType") or "").lower()
        return content_fingerprint("osym", period, ann_type, title)
    if inst and title and pub_date and app_end:
        return content_fingerprint(inst, title, pub_date, app_end, emp_type)
    if url_norm:
        return content_fingerprint(inst, url_norm, app_start, app_end)
    return content_fingerprint(inst, title, pub_date, app_start, app_end, emp_type)


def detect_duplicate_positions(positions: Iterable[ParsedPosition]) -> tuple[list[ParsedPosition], list[dict]]:
    """
    Aynı dönem + aynı tercih kodu için yinelenenleri birleştirir;
    farklı tercih kodlu ama aynı başlıklı kadroları ASLA birleştirmez.
    """
    unique: dict[str, ParsedPosition] = {}
    duplicates: list[dict] = []

    for pos in positions:
        key = f"{pos.period_code}:{pos.preference_code}"
        if key not in unique:
            unique[key] = pos
            continue
        existing = unique[key]
        if existing.original_row_text == pos.original_row_text:
            duplicates.append({
                "key": key,
                "action": "MERGED_EXACT",
                "kept_source": existing.source_document_url,
                "merged_source": pos.source_document_url,
            })
        else:
            duplicates.append({
                "key": key,
                "action": "REVIEW_REQUIRED_CONFLICT",
                "kept_source": existing.source_document_url,
                "conflict_source": pos.source_document_url,
            })
            if "CONFLICTING_DUPLICATE" not in existing.issues:
                existing.issues.append("CONFLICTING_DUPLICATE")
                existing.extraction_status = "REVIEW_REQUIRED"

    return list(unique.values()), duplicates


def detect_duplicate_announcements(announcements: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Birden fazla resmî kaynak/adaptörde yayımlanan aynı ilanı tüm doğrulanmış
    kaynak referanslarını (source_references, source_ids) koruyarak tekilleştirir.
    İdempotenttir: aynı girdi iki kez işlendiğinde sayı değişmez.
    """
    by_fp: dict[str, dict] = {}
    merges: list[dict] = []
    for ann in announcements:
        # ÖSYM dönem+tür veya kanonik URL bazlı birincil anahtar
        fp = canonical_recruitment_key(ann)
        url = ann.get("official_announcement_url") or ann.get("officialAnnouncementUrl")
        sid = ann.get("source_id") or ann.get("sourceId") or "unknown"
        existing_refs_in = list(ann.get("source_references") or ann.get("sourceReferences") or [])
        if url and url not in existing_refs_in:
            existing_refs_in.append(url)
        if fp not in by_fp:
            merged = dict(ann)
            merged["canonical_dedup_key"] = fp
            merged["canonical_source_id"] = canonical_source_id(sid)
            merged["source_references"] = list(dict.fromkeys(existing_refs_in))
            merged["source_ids"] = list(dict.fromkeys([*(ann.get("source_ids") or []), sid]))
            by_fp[fp] = merged
        else:
            existing = by_fp[fp]
            for r in existing_refs_in:
                if r and r not in existing["source_references"]:
                    existing["source_references"].append(r)
            if sid and sid not in existing["source_ids"]:
                existing["source_ids"].append(sid)
            # Daha erken bir özgün ilk keşif veya yayın tarihi varsa koru
            if not existing.get("original_publication_date_iso") and ann.get("original_publication_date_iso"):
                existing["original_publication_date_iso"] = ann.get("original_publication_date_iso")
            if not existing.get("application_deadline_iso") and ann.get("application_deadline_iso"):
                existing["application_deadline_iso"] = ann.get("application_deadline_iso")
                existing["deadline_time_verified"] = bool(ann.get("deadline_time_verified", False))
            merges.append({
                "fingerprint": fp,
                "kept_id": existing["id"],
                "merged_id": ann["id"],
                "kept_source": existing.get("source_id") or existing.get("sourceId"),
                "merged_source": sid,
            })
    return list(by_fp.values()), merges


def reconcile_qualification_references(
    positions: list[ParsedPosition],
    known_codes: set[str],
) -> tuple[int, list[str]]:
    referenced: set[str] = set()
    for pos in positions:
        referenced.update(pos.qualification_codes)
    unresolved = sorted(c for c in referenced if c not in known_codes)
    return len(referenced), unresolved


def evaluate_position_verification_stages(
    positions: list[ParsedPosition],
    known_codes: set[str],
    guide_rules_verified: bool = False,
) -> dict[str, int]:
    """
    Aşama 2.1 doğrulama durumlarını birbirinden ayırır:
    - ROW_EXTRACTION_VERIFIED: satır sütunları eksiksiz çıkarıldı
    - REQUIREMENTS_VERIFIED: tüm nitelik kodu referansları resmî belgeden çözümlendi
    - ELIGIBILITY_READY: gereksinimler + kılavuz kuralları doğrulandı (Aşama 3'e hazır)
    - REVIEW_REQUIRED: çözümlenmemiş nitelik kodu veya yapısal sorun mevcut
    """
    counts = {
        "row_extraction_verified": 0,
        "requirements_verified": 0,
        "eligibility_ready": 0,
        "review_required": 0,
    }
    for pos in positions:
        row_ok = pos.extraction_status in ("VERIFIED", "ROW_EXTRACTION_VERIFIED") and not any(
            iss in pos.issues
            for iss in ("MISSING_INSTITUTION", "MISSING_POSITION_TITLE", "MISSING_OR_INVALID_VACANCY", "NO_QUALIFICATION_CODES", "CONFLICTING_DUPLICATE")
        )
        missing = sorted(c for c in pos.qualification_codes if c not in known_codes)
        pos.unresolved_qcodes = missing

        if not row_ok:
            pos.verification_stage = "REVIEW_REQUIRED"
            pos.extraction_status = "REVIEW_REQUIRED"
            counts["review_required"] += 1
            continue

        counts["row_extraction_verified"] += 1

        if missing:
            pos.verification_stage = "REVIEW_REQUIRED"
            pos.extraction_status = "ROW_EXTRACTION_VERIFIED"
            if "UNRESOLVED_QUALIFICATION_CODE" not in pos.issues:
                pos.issues.append("UNRESOLVED_QUALIFICATION_CODE")
            counts["review_required"] += 1
            continue

        # Remove stale unresolved tag if previously set
        pos.issues = [i for i in pos.issues if i != "UNRESOLVED_QUALIFICATION_CODE"]
        counts["requirements_verified"] += 1

        if guide_rules_verified:
            pos.verification_stage = "ELIGIBILITY_READY"
            pos.extraction_status = "ELIGIBILITY_READY"
            counts["eligibility_ready"] += 1
        else:
            pos.verification_stage = "REQUIREMENTS_VERIFIED"
            pos.extraction_status = "REQUIREMENTS_VERIFIED"

    return counts

