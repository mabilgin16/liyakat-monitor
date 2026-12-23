"""Yinelenen tespit, doğrulama, karantina ve revizyon izleme motoru."""

from __future__ import annotations

import hashlib
from typing import Iterable

from .models import ParsedPosition
from .security import sanitize_text


def content_fingerprint(*parts: str | None) -> str:
    joined = "|".join(sanitize_text(p).lower() for p in parts if p)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:24]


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
    """Birden fazla resmî kaynakta yayımlanan aynı ilanı tüm kaynak referanslarını koruyarak birleştirir."""
    by_fp: dict[str, dict] = {}
    merges: list[dict] = []
    for ann in announcements:
        fp = content_fingerprint(
            ann.get("official_institution"),
            ann.get("title"),
            ann.get("publication_date_iso"),
            ann.get("application_deadline_iso"),
        )
        if fp not in by_fp:
            merged = dict(ann)
            merged["source_references"] = list(dict.fromkeys([ann.get("official_announcement_url")] if ann.get("official_announcement_url") else []))
            by_fp[fp] = merged
        else:
            existing = by_fp[fp]
            url = ann.get("official_announcement_url")
            if url and url not in existing["source_references"]:
                existing["source_references"].append(url)
            merges.append({"fingerprint": fp, "kept_id": existing["id"], "merged_id": ann["id"]})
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

