"""Production İŞKUR discovery and resumable, evidence-only PDF processing.

No paid service, no raw OCR text in persisted state, no fabricated position rows.
The public snapshot contains listing-level evidence, not eligibility-grade OCR.
"""
from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any

from .document_queue import PersistentDocumentQueue
from .iskur_nationwide_adapter import (
    IskurHttpClient, canonical_iskur_url, collect_iskur_portal,
    classify_employer_and_category, KURUM_DISI_ROOT_URL,
)
from .iskur_kamu_memur_adapter import collect_iskur_kamu_memur, KAMU_MEMUR_ROOT_URL
from .turkish_ocr_pipeline import (OcrLimits, process_pdf_document, probe_ocr_environment,
                                  PIPELINE_VERSION, PREPROCESS_VERSION, PARSER_VERSION)
from .recruitment_extractor import extract_recruitment_record

TZ = timezone(timedelta(hours=3))
SOURCE_SLOT = "iskur_kurum_disi"
SOURCE_IDS = {"iskur_kurum_disi", "iskur_kamu_memur"}
PORTALS = {"iskur_kurum_disi": KURUM_DISI_ROOT_URL, "iskur_kamu_memur": KAMU_MEMUR_ROOT_URL}
REVIEW_NOTE = "Başvuru şartları ve kadrolar doğrulanmadı. Resmî PDF belgesini inceleyin."
MAX_PAGES = 100
RECHECK_HOURS = 24


def document_url(value: str | None) -> str | None:
    safe = canonical_iskur_url(value or "")
    if safe and urlsplit(safe).path.lower().startswith("/medya/") and urlsplit(safe).path.lower().endswith(".pdf"):
        return safe
    return None


def listing_record(item: dict, now: datetime) -> dict | None:
    """Convert source row into actual camelCase snapshot contract; quota stays unknown."""
    sid = item.get("source_id")
    url = document_url(item.get("document_url"))
    employer = str(item.get("employer_raw") or item.get("title") or "").strip()
    province = str(item.get("province_name") or "").strip()
    if sid not in SOURCE_IDS or not url or not employer or not province:
        return None
    listing_url = canonical_iskur_url(item.get("province_url") or "")
    if not listing_url or urlsplit(listing_url).path != urlsplit(PORTALS[sid]).path:
        return None
    # Same canonical PDF across www variants and province pages has a stable identity.
    identity_url = url.replace("https://www.iskur.gov.tr/", "https://iskur.gov.tr/")
    aid = sid + "_" + hashlib.sha256(identity_url.encode()).hexdigest()[:24]
    kind = sid.removeprefix("iskur_")
    cls = classify_employer_and_category(employer, source_kind=kind)
    emp = cls["employment_type"]
    if emp not in {"MUNICIPAL_COMPANY_WORKER", "PUBLIC_PERMANENT_WORKER", "PUBLIC_TEMPORARY_WORKER"}:
        emp = "UNKNOWN"
    category = cls["category"]
    if cls["is_typ_or_iup"]:
        category = "TYP_IUP"
        emp = "UNKNOWN"
    deadline = item.get("deadline") or {}
    end = deadline.get("deadline_iso") or deadline.get("deadline_date_iso")
    has_time = bool(deadline.get("has_verified_deadline_time") and deadline.get("deadline_iso"))
    return {
        "id": aid, "campaignId": aid, "sourceId": sid,
        "sourceIds": [sid], "institutionId": sid,
        "officialInstitution": employer, "title": employer + (" — Kamu memur alım ilanı" if kind == "kamu_memur" else " — Kurum dışı işçi alım ilanı"),
        "category": category, "institutionType": cls["institution_type"],
        "subcategoryTags": cls["subcategory_tags"], "province": province, "city": province,
        "provincePlate": item.get("province_plate"), "employmentType": emp,
        "recruitmentMethod": "UNKNOWN", "listingKind": "RECRUITMENT",
        "announcementType": "NEW_RECRUITMENT", "announcementEvent": "ORIGINAL_RECRUITMENT",
        "campaignState": "REVIEW_REQUIRED", "lifecycleState": "DATE_UNKNOWN", "status": "DATE_UNKNOWN",
        "universalCategory": "NEW_PUBLIC_RECRUITMENT", "triageDisposition": "REVIEW_POTENTIAL_RECRUITMENT",
        "notifyPolicy": "NONE", "verificationStatus": "REVIEW_REQUIRED",
        "firstDiscoveryDateIso": now.isoformat(), "lastVerifiedIso": None,
        "publicationDateIso": None, "originalPublicationDateIso": None,
        "applicationStartDateIso": None, "applicationDeadlineIso": end,
        "deadlineTimeVerified": has_time, "officialAnnouncementUrl": url,
        "originalDocumentUrl": url, "officialApplicationUrl": None,
        "sourceReferences": [listing_url, url], "applicationInstructions": REVIEW_NOTE,
        "totalQuota": None, "kpssStatus": "UNKNOWN", "revisionNumber": 1,
        "isCancelled": False, "isTestData": False,
        "stage58ListingOnly": True, "stage58Portal": sid, "stage58ListingUrl": listing_url,
        "stage58DocumentStatus": "ANNOUNCEMENT_DISCOVERED",
    }


def is_stage58_listing(ann: dict) -> bool:
    url = document_url(ann.get("originalDocumentUrl"))
    sid = ann.get("sourceId")
    expected_id = (str(sid) + "_" + hashlib.sha256(url.replace("https://www.iskur.gov.tr/", "https://iskur.gov.tr/").encode()).hexdigest()[:24]) if url else None
    return (ann.get("stage58ListingOnly") is True
            and ann.get("id") == expected_id
            and ann.get("sourceId") in SOURCE_IDS
            and ann.get("stage58Portal") == ann.get("sourceId")
            and document_url(ann.get("originalDocumentUrl")) is not None
            and ann.get("officialAnnouncementUrl") == ann.get("originalDocumentUrl"))


def enforce_listing_review(ann: dict, now_iso: str) -> None:
    """Preserve source-backed category and unknown conditions after legacy classification."""
    if not is_stage58_listing(ann):
        return
    end = ann.get("applicationDeadlineIso")
    closed = False
    if end:
        try:
            now = datetime.fromisoformat(now_iso).astimezone(TZ)
            closed = (now.date() > datetime.fromisoformat(end).date() if len(end) == 10
                      else now >= datetime.fromisoformat(end))
        except (ValueError, TypeError):
            pass
    sid = ann["sourceId"]
    cls = classify_employer_and_category(ann["officialInstitution"], source_kind=sid.removeprefix("iskur_"))
    emp = cls["employment_type"]
    if emp not in {"MUNICIPAL_COMPANY_WORKER", "PUBLIC_PERMANENT_WORKER", "PUBLIC_TEMPORARY_WORKER"} or cls["is_typ_or_iup"]:
        emp = "UNKNOWN"
    ann.update({
        "category": "TYP_IUP" if cls["is_typ_or_iup"] else cls["category"],
        "employmentType": emp, "recruitmentMethod": "UNKNOWN",
        "announcementEvent": "ORIGINAL_RECRUITMENT",
        "announcementType": "APPLICATION_CLOSED" if closed else "NEW_RECRUITMENT",
        "campaignState": "APPLICATION_CLOSED" if closed else "REVIEW_REQUIRED",
        "lifecycleState": "CLOSED" if closed else "DATE_UNKNOWN",
        "status": "CLOSED" if closed else "DATE_UNKNOWN",
        "universalCategory": "CLOSED_APPLICATION" if closed else "NEW_PUBLIC_RECRUITMENT",
        "triageDisposition": "REVIEW_POTENTIAL_RECRUITMENT",
        "verificationStatus": "REVIEW_REQUIRED", "notifyPolicy": "NONE",
        "totalQuota": None, "kpssStatus": "UNKNOWN",
        "officialApplicationUrl": None,
    })


def load_queue(state_path: Path) -> PersistentDocumentQueue:
    return PersistentDocumentQueue(str(state_path.parent / "stage58_document_queue.json"))


def register_listing(queue: PersistentDocumentQueue, record: dict) -> None:
    aid = record["id"]
    queue.enqueue(aid, record["sourceId"], record["originalDocumentUrl"],
                  deadline_iso=record.get("applicationDeadlineIso"))
    it = queue.items[aid]
    prev = it.get("listing") or {}
    if prev:
        record["firstDiscoveryDateIso"] = prev.get("firstDiscoveryDateIso") or record["firstDiscoveryDateIso"]
        record["revisionNumber"] = int(prev.get("revisionNumber", 1)) + int(
            prev.get("applicationDeadlineIso") != record.get("applicationDeadlineIso")
            or prev.get("title") != record.get("title"))
        if prev.get("applicationDeadlineIso") != record.get("applicationDeadlineIso"):
            it["status"] = "PENDING_OCR"
            it["attempts"] = 0
            it["priority_class"] = "AMENDED_DOCUMENT"
    if prev:
        record["sourceReferences"] = sorted(set(prev.get("sourceReferences", [])) | set(record["sourceReferences"]))
    else:
        record["sourceReferences"] = sorted(record["sourceReferences"])
    it["deadline_iso"] = record.get("applicationDeadlineIso")
    it["listing"] = record


def sync_portals(queue: PersistentDocumentQueue, now: datetime, opener=None, budget_seconds=150) -> dict:
    """Check child province pages on each due pass, even if root map counts are unchanged."""
    reports = {}
    # Separate budgets avoid one portal consuming both feeds' allocation.
    for sid, collector in ((SOURCE_SLOT, collect_iskur_portal), ("iskur_kamu_memur", collect_iskur_kamu_memur)):
        client = IskurHttpClient(timeout_seconds=8, max_retries=0, deadline=time.monotonic()+budget_seconds/2, opener=opener)
        result = collector(fetch_pdfs=False, client=client, require_complete_map=True)
        accepted = 0
        invalid = 0
        for item in result.get("items") or []:
            row = listing_record(item, now)
            if row:
                register_listing(queue, row)
                accepted += 1
            else:
                invalid += 1
        report = {k: v for k, v in result.items() if k not in {"items", "preserved_previous_items", "duplicates_merged", "amendments_detected", "elapsed_seconds"}}
        report["acceptedListings"] = accepted
        report["invalidRows"] = invalid
        report["complete"] = bool(result.get("ok") and result.get("complete") and result.get("provinces_discovered") == 81
                                  and not result.get("provinces_failed") and not result.get("count_mismatches")
                                  and not invalid)
        reports[sid] = report
        queue.save()
    return reports


def _age_hours(value: str | None, now: datetime) -> float:
    try:
        return (now - datetime.fromisoformat(value)).total_seconds()/3600
    except (ValueError, TypeError):
        return float("inf")


def _page_evidence(extracted: dict, page: dict) -> dict:
    """Only non-personal candidate evidence, never raw OCR text/emails/names."""
    kpss = extracted.get("kpss") or {}
    return {
        "method": page.get("method"),
        "confidence": page.get("mean_confidence"),
        "candidateKpssStatus": kpss.get("kpss_status", "UNKNOWN"),
        "candidateKpssTypes": kpss.get("required_kpss_score_types", []),
        "candidateKpssScores": kpss.get("kpss_minimum_scores", []),
        "candidateEducationLevels": extracted.get("education_levels", []),
        "candidatePositionHintCount": len(extracted.get("position_hints", [])),
        "candidateVacancyHintCount": len(extracted.get("vacancies_found", [])),
        "evidenceCount": extracted.get("evidence_count", 0),
        "unresolved": extracted.get("unresolved_fields", []),
        "grade": "REVIEW_REQUIRED",
    }


def process_queue(queue: PersistentDocumentQueue, now: datetime, opener=None, budget_seconds=180,
                  max_steps=6, processor=process_pdf_document, environment=None) -> dict:
    """Resume one page per document per cycle; revisit changed PDFs via conditional GET.
    No candidate field is published as a verified vacancy, score or eligibility rule.
    """
    end = time.monotonic() + budget_seconds
    env = probe_ocr_environment() if environment is None else environment
    client = IskurHttpClient(timeout_seconds=8, max_retries=0, deadline=end, opener=opener)
    revision = "|".join(("stage58-v1", PIPELINE_VERSION, PREPROCESS_VERSION, PARSER_VERSION, str(env.get("tesseract_version")), str(env.get("tur_available"))))
    eligible = []
    for it in queue.items.values():
        if not it.get("listing") or not is_stage58_listing(it["listing"]):
            continue
        if it.get("processing_revision") != revision:
            it.update(processing_revision=revision, page_evidence={}, next_page=1, attempts=0,
                      status="PENDING_OCR", stage="ANNOUNCEMENT_DISCOVERED")
        # Retry exhausted entries after a cooldown; incomplete entries resume even on root 304.
        age = _age_hours(it.get("last_attempt_iso"), now)
        status = it.get("status")
        if status in ("COMPLETED", "FAILED") and age < RECHECK_HOURS:
            continue
        if status == "RETRY_SCHEDULED" and age < 0.25:
            continue
        eligible.append(it)
    def priority(it):
        deadline = it.get("deadline_iso") or "9999-12-31"
        expired = deadline[:10] < now.astimezone(TZ).date().isoformat()
        # Rotate oldest attempted first, favor active near-deadline when newly pending.
        return (expired, it.get("last_attempt_iso") or "", deadline, it["doc_key"])
    eligible.sort(key=priority)
    steps = 0
    for it in eligible[:max_steps]:
        if time.monotonic() + 12 >= end:
            break
        key = it["doc_key"]
        url = document_url(it.get("document_url"))
        if not url:
            continue
        steps += 1
        it["last_attempt_iso"] = now.isoformat()
        completed = bool(it.get("total_pages") and len(it.get("page_evidence") or {}) == it["total_pages"]
                         and int(it.get("next_page", 1)) > it["total_pages"])
        if it.get("status") == "FAILED":
            it["attempts"] = 0
        try:
            response = client.fetch(url, etag=it.get("etag") if completed else None,
                                    last_modified=it.get("last_modified") if completed else None)
            if response.get("not_modified") and completed:
                queue.mark_processed(key, stage="REQUIREMENTS_EXTRACTED")
                queue.save()
                continue
            if not response.get("ok") or not response.get("data", b"").startswith(b"%PDF-"):
                raise ValueError("PDF_FETCH_OR_FORMAT_FAILED:" + str(response.get("status")))
            data = response["data"]
            sha = hashlib.sha256(data).hexdigest()
            if sha != it.get("document_sha256"):
                it.update({"document_sha256": sha, "page_evidence": {}, "next_page": 1,
                           "attempts": 0, "stage": "DOCUMENT_RETRIEVED", "status": "PENDING_OCR", "total_pages": None})
                completed = False
            it["etag"] = response.get("etag")
            it["last_modified"] = response.get("last_modified")
            if completed:
                queue.mark_processed(key, stage="REQUIREMENTS_EXTRACTED")
                queue.save()
                continue
            page_no = int(it.get("next_page", 1))
            if page_no > MAX_PAGES:
                raise ValueError("DOCUMENT_PAGE_LIMIT_REVIEW_REQUIRED")
            result = processor(data, source_url=url, limits=OcrLimits(max_pages_per_batch=1,
                               page_timeout_seconds=8, total_timeout_seconds=30, max_retries=0),
                               env_probe=env, start_page=page_no, max_pages_override=1)
            if result.get("total_pages"):
                it["total_pages"] = result["total_pages"]
            pages = result.get("pages") or []
            if not result.get("ok") or len(pages) != 1 or not pages[0].get("ok") or pages[0].get("page_number") != page_no:
                raise ValueError("PAGE_NOT_PROCESSED")
            if pages[0].get("method") == "OCR_TESSERACT_TSV" and (
                (pages[0].get("mean_confidence") or 0) < 55 or not pages[0].get("text", "").strip()
            ):
                raise ValueError("PAGE_NOT_PROCESSED")
            extracted = extract_recruitment_record(result)
            it.setdefault("page_evidence", {})[str(page_no)] = _page_evidence(extracted, pages[0])
            it["next_page"] = page_no + 1
            it["attempts"] = 0
            it["last_error"] = None
            if page_no >= int(result["total_pages"]):
                queue.mark_processed(key, stage="REQUIREMENTS_EXTRACTED", sha256=sha)
            elif page_no >= MAX_PAGES:
                it.update(status="FAILED", stage="PARTIAL_REVIEW_REQUIRED", last_error="DOCUMENT_PAGE_LIMIT_REVIEW_REQUIRED")
            else:
                it.update(status="PENDING_OCR", stage="PARTIAL_REQUIREMENTS_EXTRACTED")
        except Exception as exc:
            # Only fixed diagnostic code; no raw document content or credentials.
            queue.mark_failed(key, str(exc) if isinstance(exc, ValueError) and str(exc).startswith(("PDF_FETCH_OR_FORMAT_FAILED:", "DOCUMENT_PAGE_LIMIT_REVIEW_REQUIRED", "PAGE_NOT_PROCESSED")) else type(exc).__name__)
        queue.save()
    return {"steps": steps, "turAvailable": bool(env.get("tur_available")),
            "ocrReady": bool(env.get("ocr_ready")),
            "pagesProcessed": sum(len(it.get("page_evidence") or {}) for it in queue.items.values()),
            **queue.build_health_summary()}


def merge_queue_listings(queue: PersistentDocumentQueue, announcements: dict, tombstones: set, now: datetime):
    for aid, it in queue.items.items():
        if aid in tombstones or not is_stage58_listing(it.get("listing") or {}):
            continue
        record = dict(it["listing"])
        old = announcements.get(aid)
        if old:
            record["firstDiscoveryDateIso"] = old.get("firstDiscoveryDateIso") or record["firstDiscoveryDateIso"]
        record["stage58DocumentStatus"] = it.get("stage", "ANNOUNCEMENT_DISCOVERED")
        if it.get("document_sha256"):
            record["documentSha256"] = it["document_sha256"]
            record["documentPagesTotal"] = it.get("total_pages")
            if it.get("status") == "COMPLETED":
                record["documentPagesProcessed"] = len(it.get("page_evidence") or {})
            else:
                record.pop("documentPagesProcessed", None)
        enforce_listing_review(record, now.isoformat())
        announcements[aid] = record
