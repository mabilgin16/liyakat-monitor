"""Production İŞKUR discovery and resumable, evidence-only PDF processing.

No paid service, no raw OCR text in persisted state, no fabricated position rows.
The public snapshot contains listing-level evidence, not eligibility-grade OCR.
"""
from __future__ import annotations

import hashlib
import re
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
from .iskur_ek1_evidence import VERSION as EK1_VERSION, ROLES as EK1_ROLES

from .iskur_form_review import VERSION as FORM_VERSION, page_features, group_document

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


def sync_portals(queue: PersistentDocumentQueue, now: datetime, opener=None, budget_seconds=240) -> dict:
    """Check child province pages on each due pass, even if root map counts are unchanged."""
    reports = {}
    # Separate budgets avoid one portal consuming both feeds' allocation.
    for sid, collector in ((SOURCE_SLOT, collect_iskur_portal), ("iskur_kamu_memur", collect_iskur_kamu_memur)):
        client = IskurHttpClient(timeout_seconds=12, max_retries=0, min_interval_seconds=0.20,
                                 deadline=time.monotonic()+budget_seconds/2, opener=opener)
        schedule = queue.province_schedule.setdefault(sid, {})
        result = collector(fetch_pdfs=False, client=client, require_complete_map=True,
                           max_workers=6, previous_state={"province_schedule": schedule})
        for plate, status in result.get("province_statuses", {}).items():
            label = status.get("status")
            # Root failure and missing entries are not child attempts.
            if status.get("slug") and label not in {"DEFERRED_BUDGET", "UNKNOWN_MAP_MISSING"}:
                entry = schedule.setdefault(plate, {})
                entry.update(last_attempt=now.isoformat(), status=label)
                if label in {"CHECKED_WITH_LISTINGS", "VERIFIED_EMPTY", "VERIFIED_EMPTY_FROM_MAP"}:
                    entry["last_success"] = now.isoformat()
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


# Bounded allowlist prevents personal names or arbitrary OCR strings from entering state.
ROLES = ("Büro Personeli", "Destek Personeli", "Temizlik Görevlisi", "Güvenlik Görevlisi",
         "Özel Güvenlik Görevlisi", "Sağlık Teknikeri", "Tekniker", "Teknisyen", "Şoför",
         "İşçi", "Aşçı", "Memur", "Mühendis", "Hemşire", "Elektrikçi", "Sekreter")
def _role_candidates(page):
    # Evidence only: explicit title and explicit integer quota on the same page.
    # OCR can suggest a candidate, but cannot establish a verified vacancy.
    method = page.get("method")
    if method not in {"NATIVE_TEXT", "OCR_TESSERACT_TSV"}:
        return []
    if method == "OCR_TESSERACT_TSV" and (page.get("mean_confidence") or 0) < 90:
        return []
    from .iskur_nationwide_adapter import tr_normalize
    roles = {tr_normalize(r): r for r in ROLES}
    titles, quotas = [], []
    for line in page.get("text", "").splitlines():
        if ":" not in line:
            continue
        lhs, rhs = line.split(":", 1)
        # Preserve punctuation on the quantity side, reject fractions/negative values.
        lhs = tr_normalize(lhs)
        line = lhs + ":" + (rhs.strip() if lhs in {"acik is sayisi", "kontenjan", "alinacak kisi sayisi", "personel sayisi"} else tr_normalize(rhs))
        m = re.fullmatch(r"(?:meslek(?: adi)?|unvan|pozisyon(?: adi)?|kadro(?: unvani)?)\s*:\s*(.+)", line)
        if m:
            titles.append(roles.get(m[1]))
        m = re.fullmatch(r"(?:acik is sayisi|kontenjan|alinacak kisi sayisi|personel sayisi)\s*:\s*([0-9]{1,4})", line)
        if m:
            quotas.append(int(m[1]))
    if len(titles) != 1 or len(quotas) != 1 or not titles[0] or not 1 <= quotas[0] <= 5000:
        return []
    return [{"title": titles[0], "quota": quotas[0], "method": method, "page": page["page_number"]}]


def safe_ek1_candidates(value, page):
    if not isinstance(value, list) or len(value) != 1:
        return []
    c = value[0]
    if (not isinstance(c, dict) or c.get("title") not in EK1_ROLES
            or type(c.get("quota")) is not int or not 1 <= c["quota"] <= 5000
            or type(page) is not int or page < 1 or c.get("page") != page
            or c.get("method") != "OCR_EK1_LAYOUT"):
        return []
    return [{"title": c["title"], "quota": c["quota"], "page": page, "method": "OCR_EK1_LAYOUT"}]


def _page_evidence(extracted: dict, page: dict, institution=None) -> dict:
    """Only non-personal candidate evidence, never raw OCR text/emails/names."""
    kpss = extracted.get("kpss") or {}
    form_review = page_features(page)
    if institution is not None:
        from .iskur_form_review import clean
        # A district candidate must also occur in the official listing's
        # institution; never persist arbitrary OCR-name-shaped tokens.
        form_review["residence"] = [r for r in form_review["residence"] if re.search(r"\b"+r[0]+r"\b",clean(institution))]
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
        "positionEvidenceVersion": 1,
        "positionCandidates": _role_candidates(page),
        "ek1EvidenceVersion": EK1_VERSION,
        "formReview": form_review,
        "ek1Candidates": safe_ek1_candidates(page.get("ek1_candidates"), page.get("page_number")),
    }


def process_queue(queue: PersistentDocumentQueue, now: datetime, opener=None, budget_seconds=420,
                  max_steps=40, processor=process_pdf_document, environment=None, batch_pages=3) -> dict:
    """Resume bounded consecutive pages per document; revisit changed PDFs via conditional GET.
    No candidate field is published as a verified vacancy, score or eligibility rule.
    """
    end = time.monotonic() + budget_seconds
    env = probe_ocr_environment() if environment is None else environment
    client = IskurHttpClient(timeout_seconds=12, max_retries=0, min_interval_seconds=0.20, deadline=end, opener=opener)
    revision = "|".join(("stage58-v1", PIPELINE_VERSION, PREPROCESS_VERSION, PARSER_VERSION))
    # Tool availability/version changes are diagnostics, not reasons to erase good pages.
    # A true parser algorithm change still triggers an explicit reprocess.
    eligible = []
    for it in queue.items.values():
        if not it.get("listing") or not is_stage58_listing(it["listing"]):
            continue
        old_revision = it.get("processing_revision") or ""
        if old_revision.startswith(revision + "|"):
            it["processing_revision"] = revision  # migrate Stage 5.8 / 5.8.1 in place
        elif old_revision != revision:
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
    def deadline_key(it):
        raw = it.get("deadline_iso")
        try:
            dt = datetime.fromisoformat(raw)
            if len(raw) == 10:
                dt = dt.replace(hour=23, minute=59, second=59, tzinfo=TZ)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
            return dt.timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            return float("inf")
    def priority(it):
        deadline = deadline_key(it)
        expired = deadline < now.timestamp()
        done = it.get("status") in {"COMPLETED", "FAILED"}
        return (done, expired, deadline, it.get("last_attempt_iso") or "", it["doc_key"])
    eligible.sort(key=priority)
    # Reserve one of each six slots for oldest work, avoiding permanent starvation.
    # First five always follow actual Istanbul deadline ordering.
    ranked = []
    while eligible:
        ranked.extend(eligible[:5])
        eligible = eligible[5:]
        if eligible:
            oldest = min(eligible, key=lambda i: (i.get("last_attempt_iso") or "", i.get("enqueued_at_iso") or "", i["doc_key"]))
            eligible.remove(oldest)
            ranked.append(oldest)
    eligible = ranked
    steps = 0
    pages_this_run = 0
    for it in eligible[:max_steps]:
        if time.monotonic() + 25 >= end:
            break
        key = it["doc_key"]
        url = document_url(it.get("document_url"))
        if not url:
            continue
        steps += 1
        it["last_attempt_iso"] = now.isoformat()
        completed = bool(it.get("total_pages") and len(it.get("page_evidence") or {}) == it["total_pages"]
                         and int(it.get("next_page", 1)) > it["total_pages"])
        # Legacy pages retain progress; re-enrich completed documents only when
        # normally due for recheck, without resetting partially processed PDFs.
        legacy_complete = completed and any(e.get("positionEvidenceVersion") != 1 or e.get("ek1EvidenceVersion") != EK1_VERSION or (e.get("formReview") or {}).get("version") != FORM_VERSION
                                            for e in it.get("page_evidence", {}).values())
        if legacy_complete:
            completed = False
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
            if sha != it.get("document_sha256") or legacy_complete:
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
            remaining = end - time.monotonic()
            count = max(1, min(int(batch_pages), 4, MAX_PAGES - page_no + 1, int(remaining // 20)))
            # Limit expensive native/OCR subprocesses, and avoid CPU oversubscription.
            result = processor(data, source_url=url, limits=OcrLimits(max_pages_per_batch=count,
                               page_timeout_seconds=18, total_timeout_seconds=min(85, max(1, remaining-15)), max_retries=0),
                               env_probe=env, start_page=page_no, max_pages_override=count)
            total = result.get("total_pages")
            if not isinstance(total, int) or isinstance(total, bool) or total < page_no:
                raise ValueError("PAGE_NOT_PROCESSED")
            if it.get("total_pages") not in (None, total):
                raise ValueError("PAGE_NOT_PROCESSED")
            it["total_pages"] = total
            advanced = 0
            for page in (result.get("pages") or [])[:count]:
                if (not page.get("ok") or page.get("page_number") != page_no or page_no > total
                        or page.get("method") not in {"NATIVE_TEXT", "OCR_TESSERACT_TSV"}
                        or not page.get("text", "").strip()
                        or (page.get("method") == "OCR_TESSERACT_TSV" and (page.get("mean_confidence") or 0) < 55)):
                    break
                extracted = extract_recruitment_record({**result, "pages": [page]})
                it.setdefault("page_evidence", {})[str(page_no)] = _page_evidence(extracted, page, it["listing"].get("officialInstitution",""))
                page_no += 1
                advanced += 1
                pages_this_run += 1
                it.update(next_page=page_no, attempts=0, last_error=None,
                          status="PENDING_OCR", stage="PARTIAL_REQUIREMENTS_EXTRACTED")
                queue.save()
            if not advanced:
                raise ValueError("PAGE_NOT_PROCESSED")
            if page_no > total and set(it["page_evidence"]) == {str(n) for n in range(1, total+1)}:
                queue.mark_processed(key, stage="REQUIREMENTS_EXTRACTED", sha256=sha)
            elif page_no > MAX_PAGES:
                it.update(status="FAILED", stage="PARTIAL_REVIEW_REQUIRED", last_error="DOCUMENT_PAGE_LIMIT_REVIEW_REQUIRED")
        except Exception as exc:
            # Only fixed diagnostic code; no raw document content or credentials.
            queue.mark_failed(key, str(exc) if isinstance(exc, ValueError) and str(exc).startswith(("PDF_FETCH_OR_FORMAT_FAILED:", "DOCUMENT_PAGE_LIMIT_REVIEW_REQUIRED", "PAGE_NOT_PROCESSED")) else type(exc).__name__)
        queue.save()
    return {"steps": steps, "pagesProcessedThisRun": pages_this_run, "eligibleDocuments": len(eligible),
            "maxDocumentSteps": max_steps, "maxPagesPerBatch": batch_pages,
            "candidateEvidencePages": sum(bool(e.get("positionCandidates") or e.get("ek1Candidates")) for it in queue.items.values() for e in (it.get("page_evidence") or {}).values()), "turAvailable": bool(env.get("tur_available")),
            "ocrReady": bool(env.get("ocr_ready")),
            "stage584ReviewReport": build_review_report(queue),
            "stage585ReviewReport": build_document_review_report(queue),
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
        # Extracted candidate is separate from canonical positions and quota.
        # Incomplete, conflicting, or mixed-evidence documents must not advertise a vacancy.
        record.pop("stage582PositionCandidates", None)
        record.pop("stage583PositionCandidates", None)
        ev = it.get("page_evidence") or {}
        if (it.get("status") == "COMPLETED" and it.get("total_pages")
                and set(ev) == {str(n) for n in range(1, it["total_pages"]+1)}
                and all(e.get("positionEvidenceVersion") == 1 for e in ev.values())):
            candidates = [c for e in ev.values() for c in e.get("positionCandidates", [])]
            if len(candidates) == 1:
                record["stage582PositionCandidates"] = [{**candidates[0], "documentSha256": it["document_sha256"],
                                                         "verificationStatus": "REVIEW_REQUIRED"}]
        if (it.get("status") == "COMPLETED" and it.get("total_pages")
                and set(ev) == {str(n) for n in range(1, it["total_pages"]+1)}
                and all(e.get("ek1EvidenceVersion") == EK1_VERSION for e in ev.values())):
            groups = [safe_ek1_candidates(ev[str(n)].get("ek1Candidates"), n)
                      for n in range(1, it["total_pages"]+1)]
            candidates = [c for g in groups for c in g]
            # Distinct titles only; repeated forms may be duplicate/corrected pages.
            if (all(groups) and len({c["title"] for c in candidates}) == len(candidates)
                    and re.fullmatch(r"[0-9a-f]{64}", it.get("document_sha256") or "")):
                record["stage583PositionCandidates"] = [
                    {**c, "documentSha256": it["document_sha256"], "verificationStatus": "REVIEW_REQUIRED"}
                    for c in candidates]
                record.pop("stage582PositionCandidates", None)
        # Never retain older candidate metadata for a new document-level
        # conflict; legacy page-only evidence is not authoritative.
        grouped, unassigned = group_document(it, safe_ek1_candidates)
        record.pop("stage58Review", None)
        if grouped and re.fullmatch(r"[0-9a-f]{64}", it.get("document_sha256") or ""):
            record["stage58Review"] = {
                "schemaVersion": 1, "documentSha256": it["document_sha256"],
                "verificationStatus": "REVIEW_REQUIRED", "notifyPolicy": "NONE",
                "documentComplete": it.get("status") == "COMPLETED",
                "unassignedPages": unassigned,
                "candidates": grouped,
            }
        if any(g["quotaConflict"] or g["identityConflict"] for g in grouped):
            record.pop("stage582PositionCandidates", None)
            record.pop("stage583PositionCandidates", None)
        enforce_listing_review(record, now.isoformat())
        announcements[aid] = record


def build_review_report(queue):
    """Page-scoped evidence, not a verified position or a notification trigger."""
    rows = []
    for aid, it in sorted(queue.items.items()):
        listing = it.get("listing") or {}
        digest = it.get("document_sha256") or ""
        if not is_stage58_listing(listing) or aid != listing.get("id") or not re.fullmatch(r"[0-9a-f]{64}", digest):
            continue
        total = it.get("total_pages")
        if type(total) is not int or total < 1:
            continue
        ev = it.get("page_evidence") or {}
        for n in range(1, min(total, MAX_PAGES)+1):
            e = ev.get(str(n)) or {}
            candidates = safe_ek1_candidates(e.get("ek1Candidates"), n) if e.get("ek1EvidenceVersion") == EK1_VERSION else []
            if not candidates and e.get("positionEvidenceVersion") == 1:
                raw = e.get("positionCandidates") or []
                if isinstance(raw, list) and len(raw) == 1:
                    c = raw[0]
                    if isinstance(c, dict) and c.get("title") in ROLES and type(c.get("quota")) is int and 1 <= c["quota"] <= 5000 and c.get("page") == n and c.get("method") in {"NATIVE_TEXT", "OCR_TESSERACT_TSV"}:
                        candidates = [{k:c[k] for k in ("title", "quota", "page", "method")}]
            for c in candidates:
                rows.append({**c, "announcementId": aid, "documentSha256": digest,
                             "sourceUrl": listing["originalDocumentUrl"], "documentPagesTotal": total,
                             "verificationStatus": "REVIEW_REQUIRED", "notifyPolicy": "NONE",
                             "requirementsStatus": "UNKNOWN"})
    return {"schemaVersion": 1, "candidateCount": len(rows), "verifiedPositionCount": 0, "candidates": rows}

def build_document_review_report(queue):
    """Document-scoped evidence for review only, independent of published positions."""
    rows=[]; unresolved=[]
    for aid,it in sorted(queue.items.items()):
        listing=it.get("listing") or {}; digest=it.get("document_sha256") or ""
        if not is_stage58_listing(listing) or aid!=listing.get("id") or not re.fullmatch(r"[0-9a-f]{64}",digest):
            continue
        grouped,unassigned=group_document(it,safe_ek1_candidates)
        for g in grouped:
            rows.append({**g,"announcementId":aid,"documentSha256":digest,"sourceUrl":listing["originalDocumentUrl"],
                         "candidateId":hashlib.sha256(f"{aid}:{digest}:{g['formPage']}".encode()).hexdigest()[:24]})
        if unassigned: unresolved.append({"announcementId":aid,"pages":unassigned})
    return {"schemaVersion":1,"candidateCount":len(rows),"verifiedPositionCount":0,
            "unassignedPages":unresolved,"candidates":rows}
