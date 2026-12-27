#!/usr/bin/env python3
"""
Stage 5.7.2 — Evidence-backed recruitment field extractor & critical field validator.

Design principles:
- NEVER fabricates missing fields or assumes unmentioned KPSS means KPSS_FREE.
- Preserves page-level evidence (source_url, sha256, page_number, excerpt, bbox,
  extraction_method, ocr_confidence, validation_status, validation_reason, parser_version).
- Detects OCR confusion patterns (0/O, 1/I/l/İ, 5/S, 8/B, broken dates/decimals, inverted negation).
- Cross-checks critical fields (deadlines vs listing metadata, KPSS score range 0..100, age 18..65).
- Distinguishes VERIFIED_NATIVE_TEXT, OCR_EXTRACTED, OCR_CORROBORATED, MANUALLY_VERIFIED,
  AMBIGUOUS, CONFLICTING_EVIDENCE, and UNKNOWN.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

PARSER_VERSION = "tur-extractor-v1"
ISTANBUL_OFFSET = "+03:00"

VALID_FIELD_STATUSES = (
    "VERIFIED_NATIVE_TEXT",
    "OCR_EXTRACTED",
    "OCR_CORROBORATED",
    "MANUALLY_VERIFIED",
    "AMBIGUOUS",
    "CONFLICTING_EVIDENCE",
    "UNKNOWN",
)


def tr_lower(value: str) -> str:
    return (value or "").replace("İ", "i").replace("I", "ı").lower()


def tr_norm(value: str) -> str:
    s = tr_lower(value)
    s = s.translate(str.maketrans({"ç": "c", "ğ": "g", "ı": "i", "ö": "o", "ş": "s", "ü": "u"}))
    return re.sub(r"\s+", " ", s).strip()


def _make_evidence(
    field_name: str,
    value: Any,
    source_url: str,
    doc_sha256: str,
    page_number: int | None,
    excerpt: str,
    extraction_method: str,
    ocr_confidence: float | None,
    validation_status: str,
    validation_reason: str,
    bbox: list[int] | None = None,
) -> dict[str, Any]:
    return {
        "field": field_name,
        "value": value,
        "source_url": source_url,
        "document_sha256": doc_sha256,
        "page_number": page_number,
        "excerpt": (excerpt or "")[:280].strip(),
        "bbox": bbox,
        "extraction_method": extraction_method,
        "ocr_confidence": ocr_confidence,
        "validation_status": validation_status if validation_status in VALID_FIELD_STATUSES else "UNKNOWN",
        "validation_reason": validation_reason,
        "parser_version": PARSER_VERSION,
        "extracted_at_iso": datetime.now(timezone.utc).isoformat(),
    }


def detect_ocr_confusion_flags(text: str) -> list[str]:
    """Detects common Turkish OCR confusion patterns in critical tokens."""
    flags: list[str] = []
    # Digit/letter confusion inside dates or KPSS scores
    if re.search(r"\b\d{1,2}[./][0OlI]{1,2}[./]20[0-9OB]{2}\b", text):
        if re.search(r"[OlIB]", re.search(r"\b\d{1,2}[./][0OlI]{1,2}[./]20[0-9OB]{2}\b", text).group(0)):  # type: ignore[union-attr]
            flags.append("DATE_DIGIT_LETTER_CONFUSION")
    if re.search(r"\bKPSS\s*[PS5][3890O]", text, re.I) and re.search(r"\bKPSS\s*[S5]", text, re.I):
        flags.append("KPSS_PREFIX_CONFUSION")
    if re.search(r"\b[7][8]\s*yaş", text, re.I):
        flags.append("SUSPICIOUS_AGE_78_CHECK_FOR_18")
    if re.search(r"\b(aranmaz|aranmamaktadır)\b", text, re.I) and re.search(r"\b(aranır|aranmaktadır)\b", text, re.I):
        flags.append("MIXED_NEGATION_AND_AFFIRMATION_IN_EXCERPT")
    if re.search(r"\d,\s+\d", text):
        flags.append("BROKEN_DECIMAL_SEPARATOR")
    return flags


def validate_kpss_score(raw_value: str) -> tuple[float | None, str, str]:
    cleaned = raw_value.replace(",", ".").replace("O", "0").replace("o", "0").strip()
    if any(ch in raw_value for ch in ("O", "o", "S", "B", "I", "l")):
        return None, "AMBIGUOUS", f"OCR_DIGIT_CONFUSION_IN_SCORE:{raw_value}"
    try:
        score = float(cleaned)
    except ValueError:
        return None, "AMBIGUOUS", f"UNPARSEABLE_SCORE:{raw_value}"
    if not (40.0 <= score <= 100.0):
        return None, "AMBIGUOUS", f"OUT_OF_TYPICAL_KPSS_RANGE:{score}"
    return score, "OCR_EXTRACTED", "VALID_KPSS_SCORE_FORMAT"


def validate_age_limit(age_val: int, role: str) -> tuple[int | None, str, str]:
    if role == "min" and age_val == 78:
        return None, "AMBIGUOUS", "SUSPICIOUS_MIN_AGE_78_LIKELY_18"
    if 15 <= age_val <= 65:
        return age_val, "OCR_EXTRACTED", "VALID_AGE_RANGE"
    return None, "AMBIGUOUS", f"OUT_OF_RANGE_AGE:{age_val}"


def _find_line_with_bbox(page: dict[str, Any], pattern: str) -> tuple[str, list[int] | None, float | None]:
    rx = re.compile(pattern, re.I)
    for ln in page.get("lines") or []:
        t = ln.get("text") or ""
        if rx.search(t):
            return t, ln.get("bbox"), ln.get("mean_conf")
    return "", None, page.get("mean_confidence")


def _extract_kpss_from_pages(
    pages: list[dict[str, Any]],
    source_url: str,
    doc_sha: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    evidence: list[dict[str, Any]] = []
    saw_free = False
    saw_required = False
    score_types: set[str] = set()
    min_scores: list[float] = []
    exam_years: set[int] = set()

    for page in pages:
        pno = page["page_number"]
        method = page["method"]
        base_status = "VERIFIED_NATIVE_TEXT" if method == "NATIVE_TEXT" else "OCR_EXTRACTED"
        txt = page.get("text") or ""
        norm = tr_norm(txt)

        # Explicit negation checks
        if re.search(r"kpss\s*(?:sarti|puani)?\s*(?:aranmaz|aranmamaktadir|yoktur|gerekmez|bulunmamaktadir)|kpss[\s\-]*siz", norm):
            saw_free = True
            ex, bbox, conf = _find_line_with_bbox(page, r"kpss")
            evidence.append(_make_evidence(
                "kpss_requirement", "EXPLICITLY_NOT_REQUIRED", source_url, doc_sha, pno,
                ex or "KPSS şartı aranmaz", method, conf, base_status, "EXPLICIT_KPSS_NEGATION_FOUND", bbox,
            ))

        # Score types (P3, P93, P94, P1, P2)
        for pt in re.findall(r"\b(?:KPSS\s*)?(P(?:1|2|3|93|94))\b", txt, re.I):
            score_types.add(pt.upper())
            saw_required = True

        # Exam years tied to KPSS
        for yr in re.findall(r"(202[0-9])\s*(?:yili\s*)?kpss|kpss\s*(202[0-9])", norm):
            yval = int(yr[0] or yr[1])
            if 2020 <= yval <= 2028:
                exam_years.add(yval)
                saw_required = True

        # Minimum score
        for sm in re.finditer(r"kpss[^.\n]{0,45}?(?:en az|asgari|taban|puan[ıi]?)[^0-9A-Za-z]{0,10}([0-9OlIS]{2,3}(?:[.,][0-9]{1,2})?)", txt, re.I):
            raw_s = sm.group(1)
            val, st, rsn = validate_kpss_score(raw_s)
            if val is not None:
                min_scores.append(val)
                saw_required = True
                ex, bbox, conf = _find_line_with_bbox(page, re.escape(raw_s))
                evidence.append(_make_evidence(
                    "kpss_minimum_score", val, source_url, doc_sha, pno,
                    ex or sm.group(0), method, conf,
                    base_status if method == "NATIVE_TEXT" else st, rsn, bbox,
                ))
            else:
                evidence.append(_make_evidence(
                    "kpss_minimum_score", None, source_url, doc_sha, pno,
                    sm.group(0), method, page.get("mean_confidence"),
                    "AMBIGUOUS", rsn, None,
                ))

        # Affirmative KPSS requirement phrase
        if re.search(r"kpss\s*(?:puan[i]?|sarti)\s*(?:aranir|aranmaktadir|gereklidir|en az)", norm):
            saw_required = True
            ex, bbox, conf = _find_line_with_bbox(page, r"kpss")
            evidence.append(_make_evidence(
                "kpss_requirement", "REQUIRED", source_url, doc_sha, pno,
                ex or "KPSS şartı", method, conf, base_status, "EXPLICIT_KPSS_REQUIRED_FOUND", bbox,
            ))

    if saw_free and saw_required:
        status = "CONFLICTING_EVIDENCE"
        kpss_state = "UNKNOWN"
    elif saw_free:
        status = "OCR_CORROBORATED" if len(evidence) >= 2 else (evidence[0]["validation_status"] if evidence else "OCR_EXTRACTED")
        kpss_state = "EXPLICITLY_NOT_REQUIRED"
    elif saw_required:
        status = "OCR_EXTRACTED"
        kpss_state = "REQUIRED"
    else:
        status = "UNKNOWN"
        kpss_state = "UNKNOWN"

    return {
        "kpss_status": kpss_state,
        "kpss_validation_status": status,
        "required_kpss_score_types": sorted(score_types),
        "kpss_minimum_scores": sorted(set(min_scores)),
        "kpss_exam_years": sorted(exam_years),
    }, evidence


def extract_recruitment_record(
    doc_result: dict[str, Any],
    listing_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Extracts structured recruitment fields and field-level evidence from a processed PDF.
    Cross-checks extracted dates against official listing metadata when provided.
    """
    meta = listing_meta or {}
    source_url = doc_result.get("source_url") or meta.get("document_url") or ""
    doc_sha = doc_result.get("sha256") or ""
    pages = doc_result.get("pages") or []

    all_text = "\n\n".join(f"[SAYFA {p['page_number']}]\n{p.get('text','')}" for p in pages)
    norm_all = tr_norm(all_text)
    confusion_flags = detect_ocr_confusion_flags(all_text)
    evidence: list[dict[str, Any]] = []

    # KPSS
    kpss_info, kpss_ev = _extract_kpss_from_pages(pages, source_url, doc_sha)
    evidence.extend(kpss_ev)

    # Education levels (evidence-only!)
    edu_levels: list[str] = []
    edu_map = [
        ("ILKOGRETIM", r"ilkogretim|ilkokul|ortaokul"),
        ("ORTAOGRETIM", r"\blise\b|ortaogretim|meslek lisesi"),
        ("ONLISANS", r"onlisans|on\s+lisans"),
        ("LISANS", r"(?<!on\s)(?<!on)\blisans\b"),
    ]
    for level_key, pat in edu_map:
        for p in pages:
            pn = tr_norm(p.get("text") or "")
            if re.search(pat, pn):
                if level_key not in edu_levels:
                    edu_levels.append(level_key)
                ex, bbox, conf = _find_line_with_bbox(p, pat.replace("on\\s+", "ön\\s*").replace("ortaogretim", "orta[oö]ğretim"))
                evidence.append(_make_evidence(
                    "education_level", level_key, source_url, doc_sha, p["page_number"],
                    ex or level_key, p["method"], conf,
                    "VERIFIED_NATIVE_TEXT" if p["method"] == "NATIVE_TEXT" else "OCR_EXTRACTED",
                    "EXPLICIT_EDUCATION_KEYWORD", bbox,
                ))
                break

    # Age limits
    age_limits: list[dict[str, Any]] = []
    for p in pages:
        txt = p.get("text") or ""
        for am in re.finditer(r"\b(\d{2})\s*(?:yaşını\s*(?:doldurmuş|tamamlamış)|yaşından\s*büyük|yaş\s*üstü|yaş\s*ve\s*üzeri)", txt, re.I):
            val, st, rsn = validate_age_limit(int(am.group(1)), "min")
            age_limits.append({"type": "MIN", "value": val, "status": st, "reason": rsn, "page": p["page_number"], "excerpt": am.group(0)})
            evidence.append(_make_evidence("age_min", val, source_url, doc_sha, p["page_number"], am.group(0), p["method"], p.get("mean_confidence"), st, rsn))
        for am in re.finditer(r"\b(\d{2})\s*(?:yaşını\s*doldurmamış|yaşından\s*gün\s*almamış|yaşından\s*küçük|yaş\s*altı|yaşını\s*aşmamış)", txt, re.I):
            val, st, rsn = validate_age_limit(int(am.group(1)), "max")
            age_limits.append({"type": "MAX", "value": val, "status": st, "reason": rsn, "page": p["page_number"], "excerpt": am.group(0)})
            evidence.append(_make_evidence("age_max", val, source_url, doc_sha, p["page_number"], am.group(0), p["method"], p.get("mean_confidence"), st, rsn))

    # Dates & cross-check against official listing metadata
    dates_found: list[str] = []
    for dm in re.findall(r"\b(\d{1,2})[./](\d{1,2})[./](202[5-8])\b", all_text):
        d, mo, y = int(dm[0]), int(dm[1]), int(dm[2])
        if 1 <= d <= 31 and 1 <= mo <= 12:
            dates_found.append(f"{y:04d}-{mo:02d}-{d:02d}")
    dates_found = sorted(set(dates_found))

    listing_dl_date = (meta.get("deadline") or {}).get("deadline_date_iso")
    deadline_corroborated = bool(listing_dl_date and listing_dl_date in dates_found)
    if listing_dl_date:
        evidence.append(_make_evidence(
            "application_deadline_date", listing_dl_date, source_url, doc_sha, None,
            (meta.get("deadline") or {}).get("raw_deadline_text") or listing_dl_date,
            "OFFICIAL_LISTING_METADATA", None,
            "OCR_CORROBORATED" if deadline_corroborated else "OCR_EXTRACTED",
            "CORROBORATED_IN_PDF_TEXT" if deadline_corroborated else "FROM_LISTING_METADATA_ONLY_CHECK_PDF",
        ))

    # Emails & application methods
    emails = sorted(set(re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", all_text)))[:10]
    app_methods: list[str] = []
    if any(k in norm_all for k in ("sahsen", "elden", "bizzat")):
        app_methods.append("IN_PERSON")
    if emails or "e-posta" in norm_all or "eposta" in norm_all:
        app_methods.append("EMAIL")
    if "posta yoluyla" in norm_all or "kargo" in norm_all or "iadeli taahhutlu" in norm_all:
        app_methods.append("POSTAL")
    if any(k in norm_all for k in ("cevrim ici", "online", "internet uzerinden", "iskur")):
        app_methods.append("ONLINE_OR_PORTAL")

    # Vacancy counts (generic, flags OCR colon-glyph confusion such as '2:1 Kişi', '<1 Kişi', '21 Kişi')
    vacancies: list[dict[str, Any]] = []
    for p in pages:
        txt = p.get("text") or ""
        # Pattern 1: Structured form "Açık İş Sayısı <sep?> <num> Kişi"
        for vm in re.finditer(r"a[çc][ıi]k\s+[iİı]ş\s+say[ıi]s[ıi]\s*([:<sS]?\s*[:\-]?\s*\d{1,4})\s*ki[şs]i", txt, re.I):
            raw_tok = vm.group(1).strip()
            has_ocr_prefix_noise = bool(re.match(r"^[<sS]|^2:1$", raw_tok))
            digits_only = re.sub(r"\D+", "", raw_tok)
            if not digits_only:
                continue
            val = int(digits_only)
            # In Turkish scanned forms, ": 1" is frequently misread by OCR as "21" or "2:1"
            suspicious_colon_digit = has_ocr_prefix_noise or (":" in raw_tok) or (val in (21, 31, 41, 71) and ":" not in vm.group(0))
            st = "AMBIGUOUS" if suspicious_colon_digit else "OCR_EXTRACTED"
            rsn = "POSSIBLE_COLON_GLYPH_CONFUSION_BEFORE_DIGIT" if suspicious_colon_digit else "EXPLICIT_VACANCY_COUNT"
            vacancies.append({
                "count": None if suspicious_colon_digit else val,
                "raw_token": raw_tok,
                "status": st,
                "reason": rsn,
                "page": p["page_number"],
                "excerpt": vm.group(0)[:100],
            })
            evidence.append(_make_evidence("vacancy_count", None if suspicious_colon_digit else val, source_url, doc_sha, p["page_number"], vm.group(0), p["method"], p.get("mean_confidence"), st, rsn))
        # Pattern 2: Explicit Turkish spelled-number corroboration, e.g., "3 (üç) aday"
        for sm in re.finditer(r"\b(\d{1,3})\s*\(([a-zçğıöşüA-ZÇĞIÖŞÜ]+)\)\s*(?:aday|ki[şs]i|personel)", txt, re.I):
            val = int(sm.group(1))
            if 1 <= val <= 500:
                vacancies.append({
                    "count": val,
                    "raw_token": sm.group(0),
                    "status": "OCR_CORROBORATED",
                    "reason": "DIGIT_AND_SPELLED_WORD_CORROBORATED",
                    "page": p["page_number"],
                    "excerpt": sm.group(0)[:100],
                })
                evidence.append(_make_evidence("vacancy_count", val, source_url, doc_sha, p["page_number"], sm.group(0), p["method"], p.get("mean_confidence"), "OCR_CORROBORATED", "DIGIT_AND_SPELLED_WORD_CORROBORATED"))
        # Pattern 3: Standard "Kadro/Alım/Kontenjan/Kişi Sayısı: N"
        for vm in re.finditer(r"(?:kadro\s*say[ıi]s[ıi]|al[ıi]nacak\s*personel\s*say[ıi]s[ıi]|ki[şs]i\s*say[ıi]s[ıi]|kontenjan|al[ıi]m\s*say[ıi]s[ıi]|ihtiya[cç]\s*say[ıi]s[ıi])\s*[:\-]?\s*(\d{1,4})\b", txt, re.I):
            val = int(vm.group(1))
            if 1 <= val <= 5000:
                vacancies.append({"count": val, "raw_token": str(val), "status": "OCR_EXTRACTED", "reason": "EXPLICIT_VACANCY_LABEL", "page": p["page_number"], "excerpt": vm.group(0)[:100]})

    # Special mandatory items
    driving_classes = sorted(set(re.findall(r"\b(B|C|D|E|G|CE|DE|D1|C1)\s*s[ıi]n[ıi]f[ıi]\s*(?:s[uü]r[uü]c[uü]|ehliyet)", all_text, re.I)))
    requires_security = bool(re.search(r"5188|ozel guvenlik", norm_all))
    requires_residence = bool(re.search(r"ikamet|oturan|sinirlari icinde|ilce sinirlari", norm_all))
    requires_experience = bool(re.search(r"deneyim|tecrube", norm_all))
    has_interview = bool(re.search(r"mulakat|sozlu sinav|gorusme", norm_all))
    has_lottery = bool(re.search(r"noter|kura", norm_all))
    gender_mention = (
        "MALE_ONLY" if re.search(r"\byaln[ıi]zca\s+erkek|\berkek\s+aday\b", all_text, re.I)
        else "FEMALE_ONLY" if re.search(r"\byaln[ıi]zca\s+kad[ıi]n|\bkad[ıi]n\s+aday\b|\bbayan\s+aday\b", all_text, re.I)
        else None
    )

    # Candidate position titles (multi-position form aware; filters out signature blocks)
    position_hints: list[dict[str, Any]] = []
    seen_hints: set[str] = set()
    signature_noise = ("sirket muduru", "belediye baskani", "vakif baskani", "kaymakam", "imza")
    for p in pages:
        for ln in p.get("lines") or []:
            t = (ln.get("text") or "").strip()
            m_pos = re.search(r"(?:kadro\s*/\s*pozisyon|meslek\s*/\s*[uü]nvan|meslek\s*ad[ıi]?|aranan\s*kadro|pozisyon)\s*[:\(\-]+\s*(.{3,100})", t, re.I)
            if not m_pos:
                continue
            cleaned_title = re.sub(r"\s+", " ", m_pos.group(1)).strip(" :;-|")
            norm_title = tr_norm(cleaned_title)
            if len(norm_title) < 4 or any(sn in norm_title for sn in signature_noise):
                continue
            if norm_title not in seen_hints:
                seen_hints.add(norm_title)
                position_hints.append({"page": p["page_number"], "title": cleaned_title[:120], "mean_conf": ln.get("mean_conf")})
                evidence.append(_make_evidence("position_title", cleaned_title[:120], source_url, doc_sha, p["page_number"], t, p["method"], ln.get("mean_conf"), "OCR_EXTRACTED", "MULTI_POSITION_FORM_LABEL", ln.get("bbox")))

    # Overall verification grade (conservative!)
    unresolved: list[str] = []
    if kpss_info["kpss_status"] == "UNKNOWN":
        unresolved.append("KPSS_REQUIREMENT_UNCONFIRMED")
    if not edu_levels:
        unresolved.append("EDUCATION_LEVEL_UNCONFIRMED")
    if not vacancies:
        unresolved.append("VACANCY_COUNT_UNCONFIRMED")
    if not position_hints:
        unresolved.append("POSITION_TITLE_REQUIRES_MANUAL_REVIEW")
    if confusion_flags:
        unresolved.extend(confusion_flags)

    verification_grade = (
        "CONFLICTING_EVIDENCE" if kpss_info["kpss_validation_status"] == "CONFLICTING_EVIDENCE"
        else "PARTIALLY_VERIFIED_OCR" if (not unresolved or len(unresolved) <= 2) and (doc_result.get("mean_ocr_confidence") or 0) >= 60
        else "OCR_EXTRACTED_REVIEW_REQUIRED"
    )

    return {
        "source_url": source_url,
        "document_sha256": doc_sha,
        "document_type": doc_result.get("document_type"),
        "total_pages": doc_result.get("total_pages"),
        "pages_processed": doc_result.get("pages_processed"),
        "mean_ocr_confidence": doc_result.get("mean_ocr_confidence"),
        "kpss": kpss_info,
        "education_levels": edu_levels,
        "age_limits": age_limits,
        "dates_found_iso": dates_found,
        "listing_deadline_iso": (meta.get("deadline") or {}).get("deadline_iso"),
        "deadline_corroborated_in_pdf": deadline_corroborated,
        "application_methods": app_methods,
        "application_emails": emails,
        "vacancies_found": vacancies[:25],
        "driving_license_classes": [c.upper() for c in driving_classes],
        "requires_security_card": requires_security,
        "requires_residence": requires_residence,
        "requires_experience": requires_experience,
        "has_interview": has_interview,
        "has_lottery": has_lottery,
        "gender_mention": gender_mention,
        "position_hints": position_hints[:30],
        "ocr_confusion_flags": confusion_flags,
        "unresolved_fields": sorted(set(unresolved)),
        "verification_grade": verification_grade,
        "parser_version": PARSER_VERSION,
        "evidence_count": len(evidence),
        "evidence": evidence[:80],
    }
