"""Yinelenen tespit, doğrulama, karantina ve revizyon izleme motoru."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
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
    Kararlı kanonik alım kimliği (kurum + resmî ref/dönem + istihdam türü + URL veya başlık/tarih/sınav özeti).
    Benzer başlıklı fakat farklı kampanyaları veya sınav olaylarını (farklı URL/dönem/sınav tarihi/referans no) ASLA birleştirmez.
    """
    from .sbb_adapter import is_sbb_listing
    if is_sbb_listing(ann):
        return ann["id"]
    inst = sanitize_text(ann.get("official_institution") or ann.get("officialInstitution") or "").lower()
    title = sanitize_text(ann.get("title") or "").lower()
    ref_no = sanitize_text(ann.get("official_reference_number") or ann.get("officialReferenceNumber") or "").lower()
    doc_id = sanitize_text(ann.get("official_document_id") or ann.get("officialDocumentId") or "").lower()
    emp_type = sanitize_text(ann.get("employment_type") or ann.get("category") or "").lower()
    url_norm = normalize_canonical_url(
        ann.get("official_announcement_url")
        or ann.get("officialAnnouncementUrl")
        or ann.get("officialUrl")
    )
    pub_date = sanitize_text(ann.get("original_publication_date_iso") or ann.get("publication_date_iso") or ann.get("publicationDateIso") or ann.get("publicationDate") or "")[:10]
    app_start = sanitize_text(ann.get("application_start_date_iso") or ann.get("applicationStartDateIso") or ann.get("applicationStart") or "")[:10]
    app_end = sanitize_text(ann.get("application_deadline_iso") or ann.get("applicationDeadlineIso") or ann.get("applicationEnd") or "")[:10]
    exam_date = _extract_date_token(
        ann.get("examDateIso")
        or ann.get("exam_date_iso")
        or ann.get("selectionDateIso")
        or ann.get("selection_date_iso")
        or ann.get("interviewDateIso")
        or ann.get("interview_date_iso")
        or ann.get("lotteryDate")
        or ann.get("lottery_date")
    )

    period_m = re.search(r"kpss[- ]?(20\d{2}\s*/\s*[12])", f"{title} {url_norm}", re.I)
    period = period_m.group(1).replace(" ", "") if period_m else ""

    if ref_no or doc_id:
        return content_fingerprint(inst, ref_no, doc_id, period, emp_type)
    if period and "osym" in canonical_source_id(ann.get("source_id") or ann.get("sourceId")):
        # ÖSYM aynı KPSS dönemi duyurularını tek kanonik kimlik altında toplar (farklı duyuru türünü korur!)
        ann_type = sanitize_text(ann.get("announcement_type") or ann.get("announcementType") or "").lower()
        return content_fingerprint("osym", period, ann_type, title)
    if inst and title and pub_date and (app_end or exam_date):
        return content_fingerprint(inst, title, pub_date, app_end, exam_date, emp_type)
    if _is_non_root_url(url_norm):
        return content_fingerprint(inst, url_norm, app_start, app_end, exam_date)
    if inst and title and exam_date:
        return content_fingerprint(inst, title, exam_date, emp_type)
    return content_fingerprint(inst, title, pub_date, app_start, app_end, exam_date, emp_type)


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


_HASH_SUFFIX_RE = re.compile(r"^[a-z0-9_]+_([0-9a-f]{24})$")
_KPSS_CENTRAL_PERIOD_RE = re.compile(r"kpss[- ]?(20\d{2})\s*/\s*([12])", re.IGNORECASE)
_ROOT_PORTAL_PATHS = {"", "/", "/tr", "/tr-tr", "/en", "/duyurular", "/ilanlar"}


def _tr_norm_text(raw: str | None) -> str:
    s = sanitize_text(raw or "").replace("İ", "i").replace("I", "ı").lower()
    s = re.sub(r"[^a-z0-9çğıöşü]+", " ", s).strip()
    return s


def _get_ann_url(ann: dict) -> str:
    return str(
        ann.get("officialAnnouncementUrl")
        or ann.get("official_announcement_url")
        or ann.get("officialUrl")
        or ann.get("originalDocumentUrl")
        or ann.get("original_document_url")
        or ""
    ).strip()


def _get_ann_start(ann: dict) -> str | None:
    for k in ("applicationStartDateIso", "application_start_date_iso", "applicationStart"):
        v = ann.get(k)
        if v and str(v).strip() and str(v).strip().upper() not in ("UNKNOWN", "DATE_UNKNOWN", "NONE", "NULL"):
            return str(v).strip()
    return None


def _get_ann_end(ann: dict) -> str | None:
    for k in ("applicationDeadlineIso", "application_deadline_iso", "applicationEnd"):
        v = ann.get(k)
        if v and str(v).strip() and str(v).strip().upper() not in ("UNKNOWN", "DATE_UNKNOWN", "NONE", "NULL"):
            return str(v).strip()
    return None


def _get_ann_event(ann: dict) -> str:
    ev = str(ann.get("announcementEvent") or "").strip()
    if ev:
        return ev
    atype = str(ann.get("announcementType") or ann.get("announcement_type") or "").strip()
    if atype in ("DEADLINE_EXTENSION", "CORRECTION_NOTICE", "DOCUMENT_SUBMISSION_NOTICE", "LOTTERY_ANNOUNCEMENT", "LOTTERY_RESULTS", "EXAM_ANNOUNCEMENT", "EXAM_RESULTS", "FINAL_PLACEMENT_RESULTS"):
        return atype
    return "ORIGINAL_RECRUITMENT"


_URL_SEQUENCE_TOKEN_RE = re.compile(r"(?:^|[/-])(duyuru-\d+|ilan-\d+|sayfa-\d+)(?:/|$)", re.IGNORECASE)
_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_EXAM_IDENTITY_EVENTS = frozenset({
    "EXAMINATION_ANNOUNCEMENT",
    "INTERVIEW_ANNOUNCEMENT",
    "LOTTERY_ANNOUNCEMENT",
    "LOTTERY_RESULT",
    "EXAMINATION_RESULT",
    "FINAL_PLACEMENT_RESULT",
})


def _extract_date_token(raw: str | None) -> str:
    if not raw:
        return ""
    s = str(raw).strip()
    if not s or s.upper() in ("UNKNOWN", "DATE_UNKNOWN", "NONE", "NULL"):
        return ""
    m = _ISO_DATE_PREFIX_RE.match(s)
    return m.group(1) if m else ""


def extract_event_identity(ann: dict) -> dict[str, str]:
    """
    Duyuru olayının kanıta dayalı kimlik bileşenlerini çıkarır.
    Asla eksik alanları uydurmaz; başlık tek başına birleştirme kanıtı değildir.
    """
    aid = str(ann.get("id") or "").strip()
    raw_sid = str(ann.get("sourceId") or ann.get("source_id") or "").strip().lower()
    canon_sid = canonical_source_id(raw_sid)
    inst_id = str(ann.get("institutionId") or "").strip().lower() or canon_sid
    norm_inst = "iskur" if inst_id.startswith("iskur") else inst_id
    ev = _get_ann_event(ann)
    title_norm = re.sub(r"\s+", " ", _tr_norm_text(ann.get("title"))).strip()
    norm_url = normalize_canonical_url(_get_ann_url(ann))
    url_seq_m = _URL_SEQUENCE_TOKEN_RE.search(urlparse(norm_url).path if norm_url else "")
    url_seq = url_seq_m.group(1).lower() if url_seq_m else ""
    ref_no = sanitize_text(ann.get("officialReferenceNumber") or ann.get("official_reference_number") or "").lower()
    doc_id = sanitize_text(ann.get("officialDocumentId") or ann.get("official_document_id") or "").lower()
    doc_ref = f"{ref_no}|{doc_id}".strip("|") if (ref_no or doc_id) else ""

    raw_parent = str(
        ann.get("parentAnnouncementId")
        or ann.get("parent_announcement_id")
        or ann.get("linkedRecruitmentId")
        or ann.get("linked_recruitment_id")
        or ""
    ).strip()
    raw_cid = str(ann.get("campaignId") or "").strip()
    parent_campaign_id = raw_parent or (raw_cid if (raw_cid and raw_cid != aid) else "")

    exam_date = _extract_date_token(
        ann.get("examDateIso")
        or ann.get("exam_date_iso")
        or ann.get("selectionDateIso")
        or ann.get("selection_date_iso")
        or ann.get("interviewDateIso")
        or ann.get("interview_date_iso")
        or ann.get("lotteryDate")
        or ann.get("lottery_date")
    )
    pub_date = _extract_date_token(
        ann.get("originalPublicationDateIso")
        or ann.get("original_publication_date_iso")
        or ann.get("publicationDateIso")
        or ann.get("publication_date_iso")
        or ann.get("publicationDate")
    )
    return {
        "id": aid,
        "norm_inst": norm_inst,
        "event_type": ev,
        "title_norm": title_norm,
        "norm_url": norm_url,
        "url_sequence_token": url_seq,
        "doc_ref": doc_ref,
        "parent_campaign_id": parent_campaign_id,
        "exam_date": exam_date,
        "publication_date": pub_date,
    }


def _is_non_root_url(norm_url: str) -> bool:
    if not norm_url:
        return False
    p = urlparse(norm_url)
    path = (p.path or "/").rstrip("/").lower()
    return bool(p.netloc) and (path not in _ROOT_PORTAL_PATHS or bool(p.query))


def _canonical_group_key_for_announcement(ann: dict) -> tuple[str, str | None]:
    """
    Evrensel, kaynak isim alanından bağımsız (cross-namespace) kampanya tekilleştirme anahtarı üretir.
    KESİN KURAL: Sınav/mülakat/kura/sonuç duyuruları ASLA yalnızca başlık eşitliğine göre birleştirilmez.
    Dönüş: (group_key, preferred_canonical_id_or_none)
    """
    aid = str(ann.get("id") or "").strip()
    raw_sid = str(ann.get("sourceId") or ann.get("source_id") or "").strip().lower()
    canon_sid = canonical_source_id(raw_sid)
    inst_id = str(ann.get("institutionId") or "").strip().lower() or canon_sid
    title = str(ann.get("title") or "")
    ident = extract_event_identity(ann)
    title_norm = ident["title_norm"]
    ev = ident["event_type"]
    norm_url = ident["norm_url"]
    ref_no = sanitize_text(ann.get("officialReferenceNumber") or ann.get("official_reference_number") or "").lower()
    doc_id = sanitize_text(ann.get("officialDocumentId") or ann.get("official_document_id") or "").lower()
    app_start = _get_ann_start(ann)
    app_end = _get_ann_end(ann)

    from .sbb_adapter import is_sbb_listing
    if is_sbb_listing(ann):
        return f"sbb-listing:{aid}", None

    # A portal row is document identity, not employer/title identity.
    from .stage58 import is_stage58_listing
    if is_stage58_listing(ann):
        return f"stage58:{raw_sid}:{normalize_canonical_url(ann['originalDocumentUrl'])}", None

    # 1) ÖSYM KPSS merkezi yerleştirme dönemi (tüm osym_* takma adlarını tek kanonik kampanyada birleştirir!)
    m_period = _KPSS_CENTRAL_PERIOD_RE.search(f"{title} {norm_url} {aid.replace('_', '/')}")
    if m_period and (canon_sid == "osym" or inst_id == "osym" or aid.startswith("osym_")):
        yr, term = m_period.group(1), m_period.group(2)
        if ev == "ORIGINAL_RECRUITMENT":
            return f"osym_kpss_central:{yr}/{term}:ORIGINAL_RECRUITMENT", f"osym_kpss_{yr}_{term}"
        return f"osym_kpss_central:{yr}/{term}:{ev}:{title_norm[:80]}", None

    # 2) Aynı resmî referans / belge numarası
    if ref_no or doc_id:
        return f"ref:{ident['norm_inst']}:{ref_no}:{doc_id}:{ev}", None

    # 3) Doğrulanmış takip olayı kimliği: kurum + olay + başlık + eşleşen DOĞRULANMIŞ ana kampanya + eşleşen DOĞRULANMIŞ sınav tarihi
    if ev in _EXAM_IDENTITY_EVENTS and ident["norm_inst"] and title_norm and ident["parent_campaign_id"] and ident["exam_date"]:
        return (
            f"followup_verified:{ident['norm_inst']}:{ev}:{ident['parent_campaign_id']}:{ident['exam_date']}:{title_norm}",
            None,
        )

    # 4) Aynı kanonik HTTPS URL (root portal URL hariç; izleme parametreleri/www/slash farkı elenir)
    if _is_non_root_url(norm_url):
        return f"url:{ident['norm_inst']}:{norm_url}:{ev}", None

    # 5) Aynı kurum + aynı 24 haneli URL hash soneki (örn. osym_9314... ve osym_amendments_9314...)
    m_hash = _HASH_SUFFIX_RE.match(aid)
    if m_hash:
        return f"hash:{canon_sid}:{m_hash.group(1)}:{ev}", None

    # 6) Sınav/mülakat/kura/sonuç duyuruları: kanonik URL, belge no veya doğrulanmış (kampanya+sınav tarihi) yoksa
    #    ASLA başlık benzerliğiyle birleştirme! Kayıtlar ayrı korunur ve çakışma inceleme kuyruğuna alınır.
    if ev in _EXAM_IDENTITY_EVENTS:
        return f"id:{aid or 'missing'}", None

    # 7) Orijinal alım ve diğer duyurularda aynı kurum + normalize başlık + olay + tarih sınırı
    date_sig = f"{(app_start or '')[:10]}|{(app_end or '')[:10]}" if (app_start or app_end) else "NO_DATE"
    if inst_id and title_norm:
        return f"title:{inst_id}:{title_norm}:{ev}:{date_sig}", None

    return f"id:{aid or 'missing'}", None


_EXPLICIT_TIME_RE = re.compile(r"T\d{2}:\d{2}")


def has_explicit_time(value: str | None) -> bool:
    """Return True only when an ISO date/datetime string includes an explicit HH:MM time component."""
    if not value or not isinstance(value, str):
        return False
    return bool(_EXPLICIT_TIME_RE.search(value.strip()))


def parse_iso_timestamp(value: str | None) -> datetime | None:
    """Parse a strict ISO-8601 timestamp (must include date and explicit time); returns None if invalid."""
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or not _EXPLICIT_TIME_RE.search(raw):
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt


def is_valid_iso_timestamp(value: str | None) -> bool:
    return parse_iso_timestamp(value) is not None


def extract_genuine_verified_timestamp(ann: dict) -> str | None:
    """Extract an existing, valid ISO-8601 verification timestamp from an announcement without fabricating one."""
    ev = ann.get("officialEvidence") if isinstance(ann.get("officialEvidence"), dict) else {}
    date_ev = ann.get("officialDateEvidence") if isinstance(ann.get("officialDateEvidence"), dict) else {}
    for candidate in (
        ann.get("lastVerifiedIso"),
        ann.get("last_verified_iso"),
        ev.get("verificationTimestampIso"),
        date_ev.get("verifiedAtIso"),
    ):
        if is_valid_iso_timestamp(candidate):
            return str(candidate).strip()
    return None


def _announcement_priority_score(
    ann: dict,
    preferred_id: str | None,
    position_counts_by_ann: dict[str, int],
) -> tuple[int, int, int, int, int, int, int, str]:
    aid = str(ann.get("id") or "")
    raw_sid = str(ann.get("sourceId") or ann.get("source_id") or "").lower()
    is_preferred_id = 1 if (preferred_id and aid == preferred_id) else 0
    is_canonical_source = 1 if (raw_sid == canonical_source_id(raw_sid)) else 0
    is_non_alias_id = 0 if any(aid.startswith(prefix + "_") for prefix in SOURCE_ALIAS_MAP) else 1
    has_evidence = 1 if (isinstance(ann.get("officialEvidence"), dict) and bool(ann.get("officialEvidence")) and extract_genuine_verified_timestamp(ann)) else 0
    has_dates = 1 if (_get_ann_start(ann) and _get_ann_end(ann)) else 0
    pos_count = position_counts_by_ann.get(aid, 0)
    quota = int(ann.get("totalQuota") or 0)
    # Tie-breaker: stable shortest/lexicographically smaller ID
    return (is_preferred_id, is_canonical_source, is_non_alias_id, has_evidence, has_dates, pos_count, quota, f"~{aid}")


def deduplicate_campaigns_globally(
    announcements: list[dict],
    positions: list[dict],
) -> tuple[list[dict], list[dict], dict[str, str], list[dict], dict]:
    """
    Tüm kurumlar ve kaynak isim alanları (source namespaces) genelinde kanonik kampanya tekilleştirmesi.
    - `osym_9314...`, `osym_amendments_9314...`, `osym_catalog_9314...`, `osym_historical_results_9314...`
      ve `osym_kpss_2026_2` gibi kopyaları tek bir kanonik kayıtta (`osym_kpss_2026_2`) birleştirir.
    - Aynı kurum + aynı kanonik URL (tracking/www/slash farkı olmadan) veya aynı başlık+tarih çiftlerini birleştirir.
    - `sourceIds`, `sourceReferences`, doğrulanmış tarihler ve TÜM pozisyonları korur.
    - Eksik/boş ID durumunda kararlı bir ID atar.
    Dönüş: (deduped_announcements, deduped_positions, alias_map, merge_events, position_audit)
    """
    pos_counts: dict[str, int] = {}
    for p in positions:
        paid = str(p.get("announcementId") or "")
        if paid:
            pos_counts[paid] = pos_counts.get(paid, 0) + 1

    # 1. Geçiş: ana grup anahtarlarına göre topla
    groups: dict[str, list[tuple[dict, str | None]]] = {}
    url_to_group: dict[str, str] = {}
    title_date_to_group: dict[str, str] = {}
    for raw_ann in announcements:
        ann = dict(raw_ann)
        # Eksik/boş id/campaignId durumunu güvenli şekilde onar
        if not str(ann.get("id") or "").strip():
            norm_u = normalize_canonical_url(_get_ann_url(ann))
            inst_fallback = canonical_source_id(ann.get("sourceId") or ann.get("source_id") or "unknown")
            ann["id"] = f"{inst_fallback}_{content_fingerprint(inst_fallback, norm_u, ann.get('title'))}"
        gkey, pref_id = _canonical_group_key_for_announcement(ann)
        from .stage58 import is_stage58_listing
        from .sbb_adapter import is_sbb_listing
        if is_stage58_listing(ann) or is_sbb_listing(ann):
            groups.setdefault(gkey, []).append((ann, pref_id))
            continue
        ev = _get_ann_event(ann)
        norm_u = normalize_canonical_url(_get_ann_url(ann))
        inst_id = str(ann.get("institutionId") or canonical_source_id(ann.get("sourceId") or ann.get("source_id") or "")).lower()
        tnorm = _tr_norm_text(ann.get("title"))

        # Aynı kanonik URL zaten başka bir gruptaysa (çelişen belge no yoksa) ona bağla
        ident = extract_event_identity(ann)
        if _is_non_root_url(norm_u) and not ident["doc_ref"]:
            uk = f"{norm_u}:{ev}"
            if uk in url_to_group:
                gkey = url_to_group[uk]
            else:
                url_to_group[uk] = gkey

        # Orijinal alım duyurularında aynı kurum + aynı başlık tarihli gruba bağlanabilir;
        # sınav/mülakat/kura takip duyuruları ASLA yalnızca başlık benzerliğiyle birleştirilmez!
        if inst_id and tnorm and ev == "ORIGINAL_RECRUITMENT":
            tk = f"{inst_id}:{tnorm}:{ev}"
            has_dates = bool(_get_ann_start(ann) or _get_ann_end(ann))
            if tk in title_date_to_group and not has_dates:
                gkey = title_date_to_group[tk]
            elif tk not in title_date_to_group and has_dates:
                title_date_to_group[tk] = gkey
            elif tk not in title_date_to_group and gkey.startswith("osym_kpss_central:"):
                title_date_to_group[tk] = gkey

        groups.setdefault(gkey, []).append((ann, pref_id))

    deduped_anns: list[dict] = []
    alias_map: dict[str, str] = {}
    merge_events: list[dict] = []

    for gkey, members in groups.items():
        # Preferred canonical ID varsa tüm grup için kullan
        group_pref_id = next((pid for _, pid in members if pid), None)
        members_sorted = sorted(
            members,
            key=lambda item: _announcement_priority_score(item[0], group_pref_id, pos_counts),
            reverse=True,
        )
        winner = dict(members_sorted[0][0])
        canon_id = str(winner["id"])
        # Yalnızca yinelenen grup varsa veya kazanan ID bir 24-hex hash takma adıysa osym_kpss_YYYY_T'ye yükselt
        is_hash_alias = bool(re.search(r"_[0-9a-f]{24}$", canon_id))
        if (
            group_pref_id
            and canon_id != group_pref_id
            and gkey.startswith("osym_kpss_central:")
            and (len(members) >= 2 or is_hash_alias)
        ):
            alias_map[canon_id] = group_pref_id
            canon_id = group_pref_id
            winner["id"] = canon_id

        canon_sid = canonical_source_id(winner.get("sourceId") or winner.get("source_id"))
        winner["sourceId"] = canon_sid
        # Eksik campaignId onarımı
        if not winner.get("campaignId") or winner.get("campaignId") in alias_map:
            winner["campaignId"] = canon_id if winner.get("parentAnnouncementId") is None else (winner.get("parentAnnouncementId") or canon_id)

        merged_sids: list[str] = list(winner.get("sourceIds") or winner.get("source_ids") or [])
        if winner.get("sourceId"):
            merged_sids.append(str(winner["sourceId"]))
        merged_refs: list[str] = list(winner.get("sourceReferences") or winner.get("source_references") or [])
        w_url = _get_ann_url(winner)
        if w_url:
            merged_refs.append(w_url)
        merged_dup_ids: list[str] = list(winner.get("mergedDuplicateIds") or [])

        for loser, _ in members_sorted[1:]:
            lid = str(loser["id"])
            if lid != canon_id:
                alias_map[lid] = canon_id
                if lid not in merged_dup_ids:
                    merged_dup_ids.append(lid)
            l_sid = str(loser.get("sourceId") or loser.get("source_id") or "")
            if l_sid:
                merged_sids.append(l_sid)
            for s in (loser.get("sourceIds") or loser.get("source_ids") or []):
                if s:
                    merged_sids.append(str(s))
            l_url = _get_ann_url(loser)
            if l_url:
                merged_refs.append(l_url)
            for r in (loser.get("sourceReferences") or loser.get("source_references") or []):
                if r:
                    merged_refs.append(str(r))

            # Eksik metadata alanlarını kazanan kayıtta güvenle tamamla
            if not _get_ann_start(winner) and _get_ann_start(loser):
                winner["applicationStartDateIso"] = _get_ann_start(loser)
                winner["applicationStart"] = _get_ann_start(loser)
            if not _get_ann_end(winner) and _get_ann_end(loser):
                loser_end = _get_ann_end(loser)
                winner["applicationDeadlineIso"] = loser_end
                winner["applicationEnd"] = loser_end
                winner["deadlineTimeVerified"] = bool(loser.get("deadlineTimeVerified")) and has_explicit_time(loser_end)
            if not winner.get("officialAnnouncementUrl") and loser.get("officialAnnouncementUrl"):
                winner["officialAnnouncementUrl"] = loser["officialAnnouncementUrl"]
            if not winner.get("officialUrl") and loser.get("officialUrl"):
                winner["officialUrl"] = loser["officialUrl"]
            if not winner.get("originalDocumentUrl") and loser.get("originalDocumentUrl"):
                winner["originalDocumentUrl"] = loser["originalDocumentUrl"]
            if int(winner.get("totalQuota") or 0) == 0 and int(loser.get("totalQuota") or 0) > 0:
                winner["totalQuota"] = int(loser["totalQuota"])
            if not winner.get("officialDateEvidence") and loser.get("officialDateEvidence"):
                winner["officialDateEvidence"] = dict(loser["officialDateEvidence"])
            if not winner.get("officialEvidence") and isinstance(loser.get("officialEvidence"), dict) and loser["officialEvidence"]:
                winner["officialEvidence"] = dict(loser["officialEvidence"])
            elif isinstance(winner.get("officialEvidence"), dict) and isinstance(loser.get("officialEvidence"), dict):
                w_ev = dict(winner["officialEvidence"])
                l_ev = loser["officialEvidence"]
                if not is_valid_iso_timestamp(w_ev.get("verificationTimestampIso")) and is_valid_iso_timestamp(l_ev.get("verificationTimestampIso")):
                    w_ev["verificationTimestampIso"] = str(l_ev["verificationTimestampIso"]).strip()
                for ek, ev_val in l_ev.items():
                    if ek not in w_ev or w_ev[ek] in (None, "", {}):
                        w_ev[ek] = ev_val
                winner["officialEvidence"] = w_ev
            if not is_valid_iso_timestamp(winner.get("lastVerifiedIso")):
                loser_genuine_ts = extract_genuine_verified_timestamp(loser)
                if loser_genuine_ts:
                    winner["lastVerifiedIso"] = loser_genuine_ts
            for _cls_k in (
                "universalCategory",
                "triageDisposition",
                "classificationEvidence",
                "quarantineReason",
                "classificationRulesVersion",
                "applicationInstructions",
                "officialReferenceNumber",
                "officialDocumentId",
                "selectionDateIso",
                "examDateIso",
                "interviewDateIso",
                "lotteryDate",
                "eventIdentityStatus",
                "identityConflictPartnerIds",
                "identityConflictReason",
            ):
                if not winner.get(_cls_k) and loser.get(_cls_k):
                    winner[_cls_k] = loser[_cls_k]

        # Kazanan kayıtta yalnızca mevcut gerçek zaman damgasını top-level ve officialEvidence arasında eşitle (asla uydurma!)
        genuine_ts = extract_genuine_verified_timestamp(winner)
        if genuine_ts:
            if not is_valid_iso_timestamp(winner.get("lastVerifiedIso")):
                winner["lastVerifiedIso"] = genuine_ts
            if isinstance(winner.get("officialEvidence"), dict) and winner["officialEvidence"]:
                w_ev = dict(winner["officialEvidence"])
                if not is_valid_iso_timestamp(w_ev.get("verificationTimestampIso")):
                    w_ev["verificationTimestampIso"] = genuine_ts
                winner["officialEvidence"] = w_ev

        # Bilinmeyen bitiş saati ASLA doğrulanmış kesin saat gibi işaretlenmez
        eff_end = _get_ann_end(winner)
        if winner.get("deadlineTimeVerified") and not has_explicit_time(eff_end):
            winner["deadlineTimeVerified"] = False
        if isinstance(winner.get("officialEvidence"), dict) and isinstance(winner["officialEvidence"].get("applicationDates"), dict):
            app_dates = dict(winner["officialEvidence"]["applicationDates"])
            app_end_ev = app_dates.get("end") or eff_end
            if app_dates.get("deadlineTimeVerified") and not has_explicit_time(str(app_end_ev or "")):
                app_dates["deadlineTimeVerified"] = False
                w_ev = dict(winner["officialEvidence"])
                w_ev["applicationDates"] = app_dates
                winner["officialEvidence"] = w_ev

        winner["sourceIds"] = list(dict.fromkeys(merged_sids))
        winner["sourceReferences"] = list(dict.fromkeys(merged_refs))
        winner["canonicalCampaignKey"] = gkey
        if merged_dup_ids:
            winner["mergedDuplicateIds"] = sorted(set(merged_dup_ids))
            merge_events.append({
                "canonicalId": canon_id,
                "canonicalCampaignKey": gkey,
                "mergedDuplicateIds": sorted(set(merged_dup_ids)),
                "sourceIdsPreserved": winner["sourceIds"],
                "sourceReferencesCount": len(winner["sourceReferences"]),
            })

        deduped_anns.append(winner)

    # parentAnnouncementId ve linkedRecruitmentId alanlarını alias_map ile güncelle
    ann_map = {str(a["id"]): a for a in deduped_anns}
    for a in deduped_anns:
        parent = a.get("parentAnnouncementId")
        if parent and str(parent) in alias_map:
            a["parentAnnouncementId"] = alias_map[str(parent)]
        linked = a.get("linkedRecruitmentId")
        if linked and str(linked) in alias_map:
            a["linkedRecruitmentId"] = alias_map[str(linked)]
        cid = a.get("campaignId")
        if cid and str(cid) in alias_map:
            a["campaignId"] = alias_map[str(cid)]

    # Pozisyonları kanonik announcementId'ye taşı ve gerçek çift pozisyonları tekilleştir
    seen_pos_keys: dict[str, dict] = {}
    remapped_pos_count = 0
    deduped_pos_count = 0
    dropped_orphan_pos: list[str] = []

    for raw_p in positions:
        p = dict(raw_p)
        orig_aid = str(p.get("announcementId") or "")
        canon_aid = alias_map.get(orig_aid, orig_aid)
        if canon_aid != orig_aid:
            p["announcementId"] = canon_aid
            remapped_pos_count += 1
        parent = ann_map.get(canon_aid)
        if parent is not None:
            p["campaignId"] = parent.get("campaignId") or canon_aid
        else:
            dropped_orphan_pos.append(str(p.get("id") or ""))
            continue

        pid = str(p.get("id") or "").strip()
        pref_code = str(p.get("positionCode") or p.get("preferenceCode") or "").strip()
        dedup_key = f"{canon_aid}::code:{pref_code}" if pref_code else f"{canon_aid}::id:{pid}"
        if dedup_key not in seen_pos_keys:
            seen_pos_keys[dedup_key] = p
        else:
            deduped_pos_count += 1

    deduped_positions = list(seen_pos_keys.values())
    position_audit = {
        "inputPositions": len(positions),
        "outputPositions": len(deduped_positions),
        "remappedAnnouncementIdCount": remapped_pos_count,
        "deduplicatedDuplicatePositionsCount": deduped_pos_count,
        "droppedOrphanPositionsCount": len(dropped_orphan_pos),
    }
    return deduped_anns, deduped_positions, alias_map, merge_events, position_audit


_LINK_STOPWORDS = frozenset({
    "ve", "ile", "icin", "için", "olan", "iliskin", "ilişkin", "hakkinda", "hakkında",
    "duyuru", "duyurusu", "ilan", "ilani", "ilanı", "tarih", "tarihi", "tarihleri",
    "yeri", "takvimi", "sonucu", "sonuçları", "sonuclari", "alımı", "alimi", "alım",
    "alim", "sürecine", "surecine", "dair", "genel", "müdürlüğü", "mudurlugu",
    "bakanlığı", "bakanligi", "başkanlığı", "baskanligi", "kurumu", "merkez", "taşra",
    "tasra", "yılı", "yili", "sözlü", "sozlu", "yazılı", "yazili", "uygulamalı",
    "uygulamali", "sınav", "sinav", "sınava", "sinava", "girmeye", "hak", "kazanan",
    "adaylar", "adayların", "mülakat", "mulakat", "kura", "noter", "son", "başvuru",
    "basvuru", "süresinin", "suresinin", "uzatılmasına", "uzatilmasina", "uzatıldı",
})

_FOLLOW_UP_LINK_EVENTS = frozenset({
    "AMENDMENT",
    "DEADLINE_EXTENSION",
    "DOCUMENT_SUBMISSION",
    "LOTTERY_ANNOUNCEMENT",
    "LOTTERY_RESULT",
    "EXAMINATION_ANNOUNCEMENT",
    "EXAMINATION_RESULT",
    "FINAL_PLACEMENT_RESULT",
})


def _meaningful_tokens(text: str | None) -> set[str]:
    norm = _tr_norm_text(text)
    return {t for t in norm.split() if len(t) >= 3 and t not in _LINK_STOPWORDS}


def link_follow_up_events(announcements: list[dict]) -> dict[str, int]:
    """
    Aşama 5.4.3: Bağlanmamış takip duyurularını YALNIZCA deterministik kanıt varsa
    (aynı kurum + ref/dönem veya güçlü sayısal kota/başlık token eşleşmesi)
    doğrulanmış bir ana `ORIGINAL_RECRUITMENT` kampanyasına bağlar.
    Yeterli kanıt yoksa `unlinkedFollowUp = True` olarak işaretler; asla tahminle bağlamaz.
    """
    parents_by_id = {
        str(a["id"]): a
        for a in announcements
        if _get_ann_event(a) == "ORIGINAL_RECRUITMENT"
    }
    stats = {"alreadyLinked": 0, "linkedDeterministically": 0, "unlinkedFollowUp": 0}
    for ann in announcements:
        ev = _get_ann_event(ann)
        if ev not in _FOLLOW_UP_LINK_EVENTS:
            continue
        existing_parent = str(ann.get("parentAnnouncementId") or ann.get("linkedRecruitmentId") or "").strip()
        if existing_parent and existing_parent in parents_by_id:
            ann["parentAnnouncementId"] = existing_parent
            ann["campaignId"] = parents_by_id[existing_parent].get("campaignId") or existing_parent
            ann["unlinkedFollowUp"] = False
            stats["alreadyLinked"] += 1
            continue
        if not existing_parent and str(ann.get("parentReferenceStatus") or "") in (
            "PARENT_QUARANTINED_UNLINKED",
            "PARENT_NOT_FOUND",
            "CYCLE_BROKEN",
            "ALIAS_CYCLE_BROKEN",
        ):
            ann["unlinkedFollowUp"] = True
            stats["unlinkedFollowUp"] += 1
            continue

        a_inst = str(ann.get("institutionId") or canonical_source_id(ann.get("sourceId") or "")).lower()
        a_title = str(ann.get("title") or "")
        a_tokens = _meaningful_tokens(a_title)
        a_ref = sanitize_text(ann.get("officialReferenceNumber") or "").lower()
        a_period_m = _KPSS_CENTRAL_PERIOD_RE.search(a_title)
        a_period = f"{a_period_m.group(1)}/{a_period_m.group(2)}" if a_period_m else ""
        a_nums = set(re.findall(r"\b\d{1,5}\b", a_title)) - {"2020", "2021", "2022", "2023", "2024", "2025", "2026", "2027", "2028"}

        best_id: str | None = None
        best_score = 0
        for pid, parent in parents_by_id.items():
            p_inst = str(parent.get("institutionId") or canonical_source_id(parent.get("sourceId") or "")).lower()
            if not a_inst or a_inst != p_inst:
                continue
            p_title = str(parent.get("title") or "")
            p_ref = sanitize_text(parent.get("officialReferenceNumber") or "").lower()
            score = 0
            if a_ref and p_ref and a_ref == p_ref:
                score += 100
            if a_period:
                p_period_m = _KPSS_CENTRAL_PERIOD_RE.search(f"{p_title} {pid.replace('_', '/')}")
                if p_period_m and f"{p_period_m.group(1)}/{p_period_m.group(2)}" == a_period:
                    score += 80
            p_tokens = _meaningful_tokens(p_title)
            overlap = a_tokens & p_tokens
            p_quota = str(int(parent.get("totalQuota") or 0))
            if p_quota != "0" and p_quota in a_nums and overlap:
                score += 40
            if len(overlap) >= 3:
                score += len(overlap) * 10
            if score > best_score:
                best_score = score
                best_id = pid

        if best_id and best_score >= 30:
            ann["parentAnnouncementId"] = best_id
            ann["linkedRecruitmentId"] = best_id
            ann["campaignId"] = parents_by_id[best_id].get("campaignId") or best_id
            ann["unlinkedFollowUp"] = False
            stats["linkedDeterministically"] += 1
        else:
            stale_ref = str(ann.get("parentAnnouncementId") or ann.get("linkedRecruitmentId") or "").strip()
            if stale_ref and stale_ref not in parents_by_id:
                ann.setdefault("originalParentAnnouncementId", stale_ref)
            ann["parentAnnouncementId"] = None
            ann["linkedRecruitmentId"] = None
            ann["unlinkedFollowUp"] = True
            stats["unlinkedFollowUp"] += 1
    return stats


_EXCLUDED_NON_RECRUITMENT_REASONS = frozenset({
    "INTERNAL_PERSONNEL_TRANSFER",
    "INTERNAL_APPOINTMENT",
    "EXISTING_EMPLOYEE_NOTICE",
    "UNRELATED_LEGISLATION",
    "UNRELATED_NEWS",
    "GENERAL_INFORMATION",
    "DEPENDENT_ON_QUARANTINED_PARENT",
})

_INDEPENDENT_EXTERNAL_RECRUITMENT_RE = re.compile(
    r"(kpss[- ]?\d{4}/[12]|merkezi\s+yerleştirme|tercih\s+kılavuzu|"
    r"\b\d{1,5}\s*(?:sürekli|daimi|geçici|sözleşmeli|kadrolu)\s+(?:işçi|personel|mühendis|memur|bilişim|sağlık|büro|destek)|"
    r"açıktan\s+atama\s+ilan|ilk\s+defa\s+atama)",
    re.I,
)


def _resolve_alias_chain(ref_id: str, alias_map: dict[str, str]) -> tuple[str, bool]:
    """Döngü korumalı alias çözümleyici: (resolved_id, cycle_detected)."""
    curr = ref_id
    visited: set[str] = set()
    while curr in alias_map:
        if curr in visited:
            return curr, True
        visited.add(curr)
        nxt = str(alias_map[curr] or "").strip()
        if not nxt or nxt == curr:
            break
        curr = nxt
    return curr, False


def _is_confirmed_non_recruitment_removal(rec: dict | None) -> bool:
    if not rec:
        return False
    reason = str(rec.get("reason") or "").upper().removeprefix("EXCLUDED_")
    triage = str(rec.get("triageDisposition") or "").upper()
    return (reason in _EXCLUDED_NON_RECRUITMENT_REASONS) or triage.startswith("QUARANTINE_")


def _has_independent_external_recruitment_evidence(ann: dict) -> bool:
    text = f"{ann.get('title') or ''} {ann.get('summary') or ''}"
    if _INDEPENDENT_EXTERNAL_RECRUITMENT_RE.search(text):
        return True
    quota = ann.get("totalQuota")
    try:
        if quota is not None and int(quota) > 0 and _get_ann_event(ann) == "ORIGINAL_RECRUITMENT":
            return True
    except (TypeError, ValueError):
        pass
    return False


def _count_orphan_references(
    announcements: list[dict],
    positions: list[dict],
    alias_map: dict[str, str],
) -> dict[str, int]:
    retained_ids = {str(a.get("id")) for a in announcements if a.get("id")}
    valid_parent_ids = {
        str(a.get("id"))
        for a in announcements
        if a.get("id") and _get_ann_event(a) == "ORIGINAL_RECRUITMENT"
    }
    orphan_ann_refs = 0
    for a in announcements:
        aid = str(a.get("id") or "")
        ev = _get_ann_event(a)
        parent_ref = str(a.get("parentAnnouncementId") or "").strip()
        linked_ref = str(a.get("linkedRecruitmentId") or "").strip()
        cid_ref = str(a.get("campaignId") or "").strip()
        is_orphan = False
        for ref in (parent_ref, linked_ref):
            if not ref:
                continue
            if ref == aid:
                is_orphan = True
            elif ev in _FOLLOW_UP_LINK_EVENTS and ref not in valid_parent_ids:
                is_orphan = True
            elif ref not in retained_ids:
                is_orphan = True
        if cid_ref and cid_ref != aid and cid_ref not in retained_ids:
            is_orphan = True
        if is_orphan:
            orphan_ann_refs += 1

    orphan_pos_refs = sum(
        1 for p in positions if str(p.get("announcementId") or "") not in retained_ids
    )
    dangling_aliases = 0
    for k, v in alias_map.items():
        resolved, cycle = _resolve_alias_chain(str(v), alias_map)
        if cycle or not resolved or resolved == str(k) or resolved not in retained_ids:
            dangling_aliases += 1

    return {
        "orphanAnnouncementReferences": orphan_ann_refs,
        "orphanPositionReferences": orphan_pos_refs,
        "danglingAliases": dangling_aliases,
        "total": orphan_ann_refs + orphan_pos_refs + dangling_aliases,
    }


def _detect_parent_cycle(
    start_id: str,
    target_ref: str,
    by_id: dict[str, dict],
    alias_map: dict[str, str],
) -> bool:
    visited = {start_id}
    curr = target_ref
    while curr:
        resolved, alias_cycle = _resolve_alias_chain(curr, alias_map)
        if alias_cycle or resolved in visited:
            return True
        visited.add(resolved)
        node = by_id.get(resolved)
        if not node:
            return False
        nxt = str(node.get("parentAnnouncementId") or node.get("linkedRecruitmentId") or "").strip()
        curr = nxt
    return False


def enforce_referential_integrity(
    announcements: list[dict],
    positions: list[dict],
    *,
    removed_records: list[dict] | None = None,
    alias_map: dict[str, str] | None = None,
    tombstones: set[str] | None = None,
) -> tuple[list[dict], list[dict], dict[str, str], dict[str, int | list[dict]]]:
    """
    Evrensel, idempotent referans bütünlüğü geçişi:
    - Sınıflandırma, karantina, tekilleştirme ve alias çözümlemesi sonrasında çalışır.
    - Ebeveyni karantinaya alınmış bağımlı takip duyurularını:
      * Yalnızca dışlanan alım dışı kampanyaya ait olduğu doğrulanıyorsa karantinaya alır
        (`DEPENDENT_ON_QUARANTINED_PARENT`).
      * Aksi hâlde `REVIEW_UNLINKED_FOLLOW_UP` olarak korur, geçersiz aktif referansı
        temizler ve özgün referansı `originalParentAnnouncementId` alanında saklar.
    - Eksik/yetim ebeveyn referanslarını temizleyip denetim izini korur.
    - Alias üzerinden eşleşen ebeveynleri kanonik ID'ye taşır; sarkık (dangling) alias'ları siler.
    - Döngüsel ebeveyn zincirlerini (`A -> A`, `A -> B -> A`) kırar.
    - `REVIEW_EVENT_IDENTITY_CONFLICT` kayıtlarını ve kanıtlarını asla birleştirmez, korur.
    """
    aliases_in = dict(alias_map or {})
    removed_by_id: dict[str, dict] = {
        str(r["id"]): dict(r)
        for r in (removed_records or [])
        if isinstance(r, dict) and r.get("id")
    }
    tombstone_set = {str(x) for x in (tombstones or set()) if x}

    before_counts = _count_orphan_references(announcements, positions, aliases_in)

    retained: list[dict] = [dict(a) for a in announcements if a.get("id")]
    quarantined_dependents: list[dict] = []
    unlinked_orphans: list[dict] = []
    aliased_resolved_count = 0
    cycles_broken_count = 0

    changed = True
    pass_guard = 0
    while changed and pass_guard < 16:
        pass_guard += 1
        changed = False
        by_id = {str(a["id"]): a for a in retained}
        valid_parent_ids = {
            str(a["id"]) for a in retained if _get_ann_event(a) == "ORIGINAL_RECRUITMENT"
        }
        next_retained: list[dict] = []

        for ann in retained:
            aid = str(ann["id"])
            ev = _get_ann_event(ann)
            is_follow_up = ev in _FOLLOW_UP_LINK_EVENTS
            is_identity_conflict = (
                ann.get("eventIdentityStatus") == "IDENTITY_CONFLICT_REVIEW_REQUIRED"
                or ann.get("triageDisposition") == "REVIEW_EVENT_IDENTITY_CONFLICT"
            )
            raw_parent = str(ann.get("parentAnnouncementId") or "").strip()
            raw_linked = str(ann.get("linkedRecruitmentId") or "").strip()
            raw_cid = str(ann.get("campaignId") or "").strip()
            primary_ref = raw_parent or raw_linked

            if not primary_ref:
                orig_ref = str(ann.get("originalParentAnnouncementId") or "").strip()
                if orig_ref and ann.get("parentReferenceStatus") is None:
                    resolved_orig, orig_cycle = _resolve_alias_chain(orig_ref, aliases_in)
                    removed_orig = None if orig_cycle else (removed_by_id.get(resolved_orig) or removed_by_id.get(orig_ref))
                    if (
                        removed_orig is not None
                        and _is_confirmed_non_recruitment_removal(removed_orig)
                        and is_follow_up
                        and not is_identity_conflict
                        and not _has_independent_external_recruitment_evidence(ann)
                    ):
                        p_reason = str(removed_orig.get("reason") or "EXCLUDED_PARENT")
                        p_triage = str(removed_orig.get("triageDisposition") or "QUARANTINE_IRRELEVANT")
                        dep_triage = (
                            "QUARANTINE_GENERAL_INFO"
                            if p_triage == "QUARANTINE_GENERAL_INFO"
                            else "QUARANTINE_IRRELEVANT"
                        )
                        dep_rec = {
                            "id": aid,
                            "title": ann.get("title"),
                            "institution": ann.get("officialInstitution"),
                            "reason": "DEPENDENT_ON_QUARANTINED_PARENT",
                            "parentAnnouncementId": orig_ref,
                            "originalParentAnnouncementId": orig_ref,
                            "parentQuarantineReason": p_reason,
                            "universalCategory": ann.get("universalCategory"),
                            "triageDisposition": dep_triage,
                            "quarantineReason": (
                                f"Bağlı olduğu ana duyuru ({orig_ref}) alım dışı ({p_reason}) olarak "
                                "karantinaya alındığı için bu takip duyurusu da karantinaya alındı."
                            ),
                            "officialUrl": _get_ann_url(ann),
                        }
                        removed_by_id[aid] = dep_rec
                        tombstone_set.add(aid)
                        quarantined_dependents.append(dep_rec)
                        changed = True
                        continue
                    status_tag = (
                        "PARENT_QUARANTINED_UNLINKED"
                        if (removed_orig is not None or (not orig_cycle and (resolved_orig in tombstone_set or orig_ref in tombstone_set)))
                        else "PARENT_NOT_FOUND"
                    )
                    ann["parentReferenceStatus"] = status_tag
                    if removed_orig is not None:
                        ann["parentQuarantineReason"] = str(removed_orig.get("reason") or "EXCLUDED_PARENT")
                    if is_follow_up:
                        ann["unlinkedFollowUp"] = True
                        if not is_identity_conflict:
                            ann["triageDisposition"] = "REVIEW_UNLINKED_FOLLOW_UP"
                    unlinked_orphans.append({
                        "id": aid,
                        "title": ann.get("title"),
                        "originalParentAnnouncementId": orig_ref,
                        "status": status_tag,
                    })
                    changed = True

                if raw_cid and raw_cid != aid and raw_cid not in by_id:
                    resolved_cid, cid_cycle = _resolve_alias_chain(raw_cid, aliases_in)
                    if not cid_cycle and resolved_cid in by_id:
                        ann["campaignId"] = resolved_cid
                        aliased_resolved_count += 1
                    else:
                        ann.setdefault("originalCampaignId", raw_cid)
                        ann["campaignId"] = aid
                    changed = True
                next_retained.append(ann)
                continue

            # 1. Alias çözümlemesi ve alias döngüsü kontrolü
            resolved_ref, alias_cycle = _resolve_alias_chain(primary_ref, aliases_in)
            if alias_cycle:
                ann.setdefault("originalParentAnnouncementId", primary_ref)
                ann["parentAnnouncementId"] = None
                ann["linkedRecruitmentId"] = None
                ann["campaignId"] = aid
                ann["parentReferenceStatus"] = "ALIAS_CYCLE_BROKEN"
                if is_follow_up:
                    ann["unlinkedFollowUp"] = True
                    if not is_identity_conflict:
                        ann["triageDisposition"] = "REVIEW_UNLINKED_FOLLOW_UP"
                cycles_broken_count += 1
                unlinked_orphans.append({
                    "id": aid,
                    "title": ann.get("title"),
                    "originalParentAnnouncementId": primary_ref,
                    "status": "ALIAS_CYCLE_BROKEN",
                })
                changed = True
                next_retained.append(ann)
                continue

            # 2. Döngü / öz-referans kontrolü
            if primary_ref == aid or resolved_ref == aid or _detect_parent_cycle(aid, resolved_ref, by_id, aliases_in):
                ann.setdefault("originalParentAnnouncementId", primary_ref)
                ann["parentAnnouncementId"] = None
                ann["linkedRecruitmentId"] = None
                ann["campaignId"] = aid
                ann["parentReferenceStatus"] = "CYCLE_BROKEN"
                if is_follow_up:
                    ann["unlinkedFollowUp"] = True
                    if not is_identity_conflict:
                        ann["triageDisposition"] = "REVIEW_UNLINKED_FOLLOW_UP"
                cycles_broken_count += 1
                unlinked_orphans.append({
                    "id": aid,
                    "title": ann.get("title"),
                    "originalParentAnnouncementId": primary_ref,
                    "status": "CYCLE_BROKEN",
                })
                changed = True
                next_retained.append(ann)
                continue

            # 3. Geçerli korunan ebeveyn kontrolü
            parent_valid = (
                resolved_ref in valid_parent_ids if is_follow_up else resolved_ref in by_id
            )
            if parent_valid:
                target_parent = by_id[resolved_ref]
                if resolved_ref != primary_ref:
                    ann.setdefault("aliasedFromParentId", primary_ref)
                    aliased_resolved_count += 1
                    changed = True
                if raw_parent != resolved_ref or raw_linked != resolved_ref:
                    ann["parentAnnouncementId"] = resolved_ref
                    ann["linkedRecruitmentId"] = resolved_ref
                    changed = True
                target_cid = str(target_parent.get("campaignId") or resolved_ref)
                if raw_cid != target_cid:
                    ann["campaignId"] = target_cid
                    changed = True
                if is_follow_up and ann.get("unlinkedFollowUp") is not False:
                    ann["unlinkedFollowUp"] = False
                next_retained.append(ann)
                continue

            # 4. Ebeveyn karantinaya alınmış mı?
            removed_parent = removed_by_id.get(resolved_ref) or removed_by_id.get(primary_ref)
            parent_was_tombstoned = (resolved_ref in tombstone_set) or (primary_ref in tombstone_set)

            if (
                removed_parent is not None
                and _is_confirmed_non_recruitment_removal(removed_parent)
                and is_follow_up
                and not is_identity_conflict
                and not _has_independent_external_recruitment_evidence(ann)
            ):
                p_reason = str(removed_parent.get("reason") or "EXCLUDED_PARENT")
                p_triage = str(removed_parent.get("triageDisposition") or "QUARANTINE_IRRELEVANT")
                dep_triage = (
                    "QUARANTINE_GENERAL_INFO"
                    if p_triage == "QUARANTINE_GENERAL_INFO"
                    else "QUARANTINE_IRRELEVANT"
                )
                dep_rec = {
                    "id": aid,
                    "title": ann.get("title"),
                    "institution": ann.get("officialInstitution"),
                    "reason": "DEPENDENT_ON_QUARANTINED_PARENT",
                    "parentAnnouncementId": primary_ref,
                    "originalParentAnnouncementId": primary_ref,
                    "parentQuarantineReason": p_reason,
                    "universalCategory": ann.get("universalCategory"),
                    "triageDisposition": dep_triage,
                    "quarantineReason": (
                        f"Bağlı olduğu ana duyuru ({primary_ref}) alım dışı ({p_reason}) olarak "
                        "karantinaya alındığı için bu takip duyurusu da karantinaya alındı."
                    ),
                    "officialUrl": _get_ann_url(ann),
                }
                removed_by_id[aid] = dep_rec
                tombstone_set.add(aid)
                quarantined_dependents.append(dep_rec)
                changed = True
                continue

            # 5. Eksik / doğrulanamayan / bağımsız kanıtlı ebeveyn -> koru, aktif ref temizle, denetim izi tut
            status_tag = (
                "PARENT_QUARANTINED_UNLINKED"
                if (removed_parent is not None or parent_was_tombstoned)
                else "PARENT_NOT_FOUND"
            )
            ann.setdefault("originalParentAnnouncementId", primary_ref)
            ann["parentAnnouncementId"] = None
            ann["linkedRecruitmentId"] = None
            ann["campaignId"] = aid
            ann["parentReferenceStatus"] = status_tag
            if removed_parent is not None:
                ann["parentQuarantineReason"] = str(removed_parent.get("reason") or "EXCLUDED_PARENT")
            if is_follow_up:
                ann["unlinkedFollowUp"] = True
                if not is_identity_conflict:
                    ann["triageDisposition"] = "REVIEW_UNLINKED_FOLLOW_UP"
            unlinked_orphans.append({
                "id": aid,
                "title": ann.get("title"),
                "originalParentAnnouncementId": primary_ref,
                "status": status_tag,
            })
            changed = True
            next_retained.append(ann)

        retained = next_retained

    # 6. Son retained kümesine göre kimlik çakışması partner listelerini temizle (çelişki durumunu bozmadan)
    final_by_id = {str(a["id"]): a for a in retained}
    final_ids = set(final_by_id.keys())
    for ann in retained:
        aid = str(ann["id"])
        if _get_ann_event(ann) == "ORIGINAL_RECRUITMENT" and not ann.get("parentAnnouncementId") and not ann.get("linkedRecruitmentId"):
            old_cid = str(ann.get("campaignId") or aid)
            if old_cid != aid:
                ann.setdefault("originalCampaignId", old_cid)
                ann["campaignId"] = aid
    for ann in retained:
        aid = str(ann["id"])
        raw_ref = str(ann.get("parentAnnouncementId") or ann.get("linkedRecruitmentId") or "")
        if raw_ref in final_ids:
            ann["campaignId"] = raw_ref
        elif str(ann.get("campaignId") or aid) not in final_ids:
            ann["campaignId"] = aid
        partners = ann.get("identityConflictPartnerIds")
        if isinstance(partners, list):
            clean_partners = [str(pid) for pid in partners if str(pid) in final_ids and str(pid) != str(ann["id"])]
            ann["identityConflictPartnerIds"] = clean_partners

    # 7. Sarkık (dangling) alias kayıtlarını temizle
    clean_aliases: dict[str, str] = {}
    dangling_aliases_removed = 0
    for k, v in sorted(aliases_in.items()):
        ks = str(k).strip()
        vs = str(v).strip()
        if not ks or not vs:
            dangling_aliases_removed += 1
            continue
        resolved, alias_cycle = _resolve_alias_chain(vs, aliases_in)
        if alias_cycle or not resolved or resolved == ks or resolved not in final_ids or resolved in tombstone_set:
            dangling_aliases_removed += 1
            continue
        clean_aliases[ks] = resolved

    # 8. Yetim pozisyonları çıkar, kalanların announcementId ve campaignId alanlarını eşitle
    clean_positions: list[dict] = []
    dropped_orphan_positions = 0
    for raw_p in positions:
        p = dict(raw_p)
        orig_aid = str(p.get("announcementId") or "").strip()
        resolved_aid, p_cycle = _resolve_alias_chain(orig_aid, clean_aliases)
        if p_cycle or resolved_aid not in final_by_id:
            dropped_orphan_positions += 1
            continue
        p["announcementId"] = resolved_aid
        p["campaignId"] = final_by_id[resolved_aid].get("campaignId") or resolved_aid
        clean_positions.append(p)

    after_counts = _count_orphan_references(retained, clean_positions, clean_aliases)
    audit = {
        "orphanReferencesBefore": before_counts["total"],
        "orphanReferencesAfter": after_counts["total"],
        "orphanBreakdownBefore": before_counts,
        "orphanBreakdownAfter": after_counts,
        "quarantinedDependentEventsCount": len(quarantined_dependents),
        "quarantinedDependentEvents": quarantined_dependents,
        "unlinkedOrphanedFollowUpsCount": len(unlinked_orphans),
        "unlinkedOrphanedFollowUps": unlinked_orphans,
        "aliasedParentReferencesResolvedCount": aliased_resolved_count,
        "circularReferencesBrokenCount": cycles_broken_count,
        "danglingAliasesRemovedCount": dangling_aliases_removed,
        "droppedOrphanPositionsCount": dropped_orphan_positions,
    }
    return retained, clean_positions, clean_aliases, audit


def detect_event_identity_conflicts(announcements: list[dict]) -> dict[str, int]:
    """
    Aynı kurum + aynı olay türü + aynı normalize başlığa sahip fakat birleştirilmemiş kayıtları denetler:
    - En az bir doğrulanmış ayırt edici alan farklıysa (exam_date, parent_campaign_id, doc_ref,
      veya exam_date eşit değilken farklı publication_date):
      -> `eventIdentityStatus = "DISTINCT_EVENT_VERIFIED"` (ikisi de ayrı olay olarak korunur).
    - Farklı kanonik non-root URL'lere sahip (ör. `duyuru-1/` ve `duyuru-3/`) ancak ayırt edici
      resmî kanıt eksikse (exam_date / doc_ref / parent_campaign_id / publication_date çelişkisi yok):
      -> İkisi de BİRLEŞTİRİLMEZ; `eventIdentityStatus = "IDENTITY_CONFLICT_REVIEW_REQUIRED"`,
         `identityConflictPartnerIds` ve Türkçe `identityConflictReason` ile inceleme kuyruğuna alınır.
    """
    buckets: dict[tuple[str, str, str], list[tuple[dict, dict[str, str]]]] = {}
    for ann in announcements:
        ev = _get_ann_event(ann)
        if ev not in _EXAM_IDENTITY_EVENTS:
            continue
        ann.pop("eventIdentityStatus", None)
        ann.pop("identityConflictPartnerIds", None)
        ann.pop("identityConflictReason", None)
        ident = extract_event_identity(ann)
        if not ident["norm_inst"] or not ident["title_norm"]:
            continue
        key = (ident["norm_inst"], ev, ident["title_norm"])
        buckets.setdefault(key, []).append((ann, ident))

    stats = {
        "distinctEventsVerifiedCount": 0,
        "identityConflictRecordsCount": 0,
        "identityConflictGroupsCount": 0,
    }
    for key, members in buckets.items():
        if len(members) < 2:
            continue
        # Tüm çiftler arasında doğrulanmış ayırt edici kanıt olup olmadığını denetle
        group_has_ambiguous = False
        ambiguous_partners: dict[str, set[str]] = {}
        distinct_ids: set[str] = set()
        for i in range(len(members)):
            ann_i, id_i = members[i]
            for j in range(i + 1, len(members)):
                ann_j, id_j = members[j]
                diff_reasons: list[str] = []
                if id_i["exam_date"] and id_j["exam_date"] and id_i["exam_date"] != id_j["exam_date"]:
                    diff_reasons.append(f"sınav tarihi ({id_i['exam_date']} != {id_j['exam_date']})")
                if id_i["parent_campaign_id"] and id_j["parent_campaign_id"] and id_i["parent_campaign_id"] != id_j["parent_campaign_id"]:
                    diff_reasons.append(f"ana kampanya ({id_i['parent_campaign_id']} != {id_j['parent_campaign_id']})")
                if id_i["doc_ref"] and id_j["doc_ref"] and id_i["doc_ref"] != id_j["doc_ref"]:
                    diff_reasons.append(f"belge no ({id_i['doc_ref']} != {id_j['doc_ref']})")
                if (
                    id_i["publication_date"]
                    and id_j["publication_date"]
                    and id_i["publication_date"] != id_j["publication_date"]
                    and not (id_i["exam_date"] and id_i["exam_date"] == id_j["exam_date"])
                ):
                    diff_reasons.append(f"yayın tarihi ({id_i['publication_date']} != {id_j['publication_date']})")

                if diff_reasons:
                    distinct_ids.add(id_i["id"])
                    distinct_ids.add(id_j["id"])
                else:
                    group_has_ambiguous = True
                    ambiguous_partners.setdefault(id_i["id"], set()).add(id_j["id"])
                    ambiguous_partners.setdefault(id_j["id"], set()).add(id_i["id"])

        if group_has_ambiguous:
            stats["identityConflictGroupsCount"] += 1
            suffixes = sorted({id_m["url_sequence_token"] for _, id_m in members if id_m["url_sequence_token"]})
            suffix_note = f" (URL sonekleri: {', '.join(suffixes)})" if suffixes else ""
            for ann_m, id_m in members:
                mid = id_m["id"]
                if mid in ambiguous_partners:
                    ann_m["eventIdentityStatus"] = "IDENTITY_CONFLICT_REVIEW_REQUIRED"
                    ann_m["identityConflictPartnerIds"] = sorted(ambiguous_partners[mid])
                    ann_m["identityConflictReason"] = (
                        f"Aynı kurum ve başlığa sahip farklı resmî URL kayıtları{suffix_note}; "
                        "sınav tarihi, belge numarası, yayın tarihi veya ana kampanya kanıtı eksik olduğu için "
                        "birleştirilmedi ve olay kimliği inceleme kuyruğuna alındı."
                    )
                    stats["identityConflictRecordsCount"] += 1
                elif mid in distinct_ids:
                    ann_m["eventIdentityStatus"] = "DISTINCT_EVENT_VERIFIED"
                    stats["distinctEventsVerifiedCount"] += 1
        else:
            for ann_m, id_m in members:
                if id_m["id"] in distinct_ids:
                    ann_m["eventIdentityStatus"] = "DISTINCT_EVENT_VERIFIED"
                    stats["distinctEventsVerifiedCount"] += 1
    return stats
