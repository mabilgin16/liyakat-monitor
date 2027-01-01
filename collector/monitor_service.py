#!/usr/bin/env python3
"""
Aşama 5.2 Üretim Merkezî Resmî Kaynak İzleyici ve Değişiklik Algılayıcı.

Açık modlar:
  --mode collect   (Varsayılan üretim orkestratörü)
      1. ExecutionLock alır
      2. Kalıcı `monitor_state.json` ve son doğrulanmış (last-known-good) snapshot'ı yükler
      3. Yalnızca süresi gelen (`target_interval_minutes`) kaynakları belirler (veya `--force`)
      4. Gerçek HTTPS koşullu istek + adaptörleri çalıştırır (ETag/Last-Modified/strict TLS)
      5. İlan dışı içerikleri (sonuç, terfi, ihale, haber) eler
      6. Doğrulama & karantina kapısından geçirir (başarısız/boş çekim eski veriyi ASLA silmez!)
      7. Dokunulmamış kaynakların özgün `lastVerifiedIso` zaman damgasını korur
      8. İçerik değiştiyse sürümü monotonik artırıp yeni snapshot & değişim olaylarını kaydeder
      9. Güncel kaynak sağlık durumunu ve non-PII JSONL olay günlüğünü yazar
  --mode dry-run   (Açık test/yapılandırma modu; canlı başarı OLARAK raporlanmaz)
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import gzip
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collector.classification import (
    OPPORTUNITY_NOTIFICATION_TYPES,
    POSITION_CREATING_TYPES,
    SUBSEQUENT_NOTICE_TYPES,
    UPDATE_NOTIFICATION_TYPES,
    classify_announcement,
    link_notice_to_original,
)
from collector.dedup_and_validation import (
    canonical_recruitment_key,
    canonical_source_id,
    enforce_referential_integrity,
    _count_orphan_references,
    extract_genuine_verified_timestamp,
    has_explicit_time,
    normalize_canonical_url,
)
from collector.live_adapters import _SafeOfficialRedirectHandler, run_source_adapter
from collector.models import ISTANBUL_TZ, now_istanbul_iso
from collector.universal_classifier import (
    CLASSIFICATION_RULES_VERSION,
    EXCLUDED_NON_RECRUITMENT_EVENTS,
    classify_record as _classify_universal,
)
from publish_snapshot import canonical_content_sha256

SCHEDULE_PATH = ROOT / "monitoring_schedule.json"
STATE_PATH = ROOT / "data" / "monitor_state.json"
LOCK_PATH = ROOT / "data" / ".monitor.lock"
LOG_PATH = ROOT / "data" / "monitor_events.jsonl"
BASELINE_SNAPSHOT_GZ = ROOT / "data" / "liyakat_snapshot_v3.json.gz"
LATEST_GOOD_SNAPSHOT_GZ = ROOT / "data" / "latest_good_snapshot.json.gz"
LAST_RUN_SUMMARY_PATH = ROOT / "data" / "last_run_summary.json"

OSYM_PERIOD_RE = re.compile(r"KPSS[- ]?(20\d{2})\s*/\s*([12])", re.IGNORECASE)
ALLOWED_HOSTS = {
    "osym.gov.tr", "www.osym.gov.tr", "dokuman.osym.gov.tr",
    "kamuilan.sbb.gov.tr", "kariyerkapisi.gov.tr", "isealimkariyerkapisi.cbiko.gov.tr",
    "iskur.gov.tr", "esube.iskur.gov.tr", "ilan.gov.tr", "www.ilan.gov.tr",
    "yerelyonetimler.csb.gov.tr", "resmigazete.gov.tr", "www.resmigazete.gov.tr",
    "yok.gov.tr", "ilan.yok.gov.tr", "adalet.gov.tr", "pgm.adalet.gov.tr",
    "saglik.gov.tr", "yhgm.saglik.gov.tr", "personeltemin.msb.gov.tr",
    "pa.edu.tr", "www.pa.edu.tr", "jandarma.gov.tr", "www.jandarma.gov.tr",
    "ogm.gov.tr", "www.ogm.gov.tr", "diyanet.gov.tr", "www.diyanet.gov.tr",
    "gsb.gov.tr", "ms.hmb.gov.tr",
    "mevzuat.gov.tr", "www.mevzuat.gov.tr",
    "egm.gov.tr", "www.egm.gov.tr",
    "msb.gov.tr", "www.msb.gov.tr",
    "msu.edu.tr", "www.msu.edu.tr",
    "jsga.edu.tr", "www.jsga.edu.tr",
    "ptm.jandarma.gov.tr",
    "sg.gov.tr", "www.sg.gov.tr",
    "cte.adalet.gov.tr",
    "ticaret.gov.tr", "www.ticaret.gov.tr",
    "afad.gov.tr", "www.afad.gov.tr",
}


class ExecutionLock:
    """File-based advisory lock preventing overlapping scheduler runs."""

    def __init__(self, path: Path = LOCK_PATH) -> None:
        self.path = path
        self._fp: Any = None

    def __enter__(self) -> "ExecutionLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = open(self.path, "w", encoding="utf-8")
        try:
            fcntl.flock(self._fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._fp.close()
            raise RuntimeError("Overlapping collector run blocked by execution lock") from exc
        self._fp.write(f"pid_lock:{datetime.now(timezone.utc).isoformat()}\n")
        self._fp.flush()
        return self

    def __exit__(self, *_: Any) -> None:
        if self._fp:
            try:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            finally:
                self._fp.close()


@dataclass
class ChangeEvent:
    event_id: str
    source_id: str
    announcement_id: str
    position_id: str | None
    change_type: str
    previous_value: Any
    new_value: Any
    official_evidence: str
    detected_at_utc: str
    verification_status: str = "VERIFIED"


@dataclass
class FetchOutcome:
    source_id: str
    status_code: int | None
    not_modified: bool
    body: bytes | None
    etag: str | None
    last_modified: str | None
    sha256: str | None
    health_status: str
    error_message: str | None = None
    attempts: int = 1
    final_url: str | None = None


def discover_osym_periods_from_html(html_text: str) -> list[str]:
    found = set()
    for yr, term in OSYM_PERIOD_RE.findall(html_text):
        found.add(f"KPSS-{yr}/{term}")
    return sorted(found, reverse=True)


def validate_official_url(url: str) -> bool:
    m = re.match(r"^https://([^/:?#]+)", url.strip(), re.IGNORECASE)
    if not m:
        return False
    host = m.group(1).lower()
    return host in ALLOWED_HOSTS or any(host.endswith("." + h) for h in ALLOWED_HOSTS)


def compute_backoff_delay(attempt: int, base: float = 1.5, jitter_max: float = 0.5) -> float:
    return (base * (2 ** max(0, attempt - 1))) + random.uniform(0.0, jitter_max)


def fetch_conditional(
    source_id: str,
    url: str,
    prev_etag: str | None = None,
    prev_last_modified: str | None = None,
    timeout_seconds: int = 20,
    max_bytes: int = 25 * 1024 * 1024,
    max_attempts: int = 3,
    opener: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> FetchOutcome:
    if not validate_official_url(url):
        return FetchOutcome(
            source_id=source_id,
            status_code=None,
            not_modified=False,
            body=None,
            etag=prev_etag,
            last_modified=prev_last_modified,
            sha256=None,
            health_status="ACCESS_RESTRICTED",
            error_message="URL not in verified official domain allowlist",
        )

    headers = {"User-Agent": "LiyakatPublicRecruitmentMonitor/2.0 (+official-public-data-only)"}
    if prev_etag:
        headers["If-None-Match"] = prev_etag
    if prev_last_modified:
        headers["If-Modified-Since"] = prev_last_modified

    req = urllib.request.Request(url, headers=headers)
    if opener is not None:
        open_fn = opener
    else:
        import ssl
        https_handler = urllib.request.HTTPSHandler(context=ssl.create_default_context())
        safe_opener = urllib.request.build_opener(https_handler, _SafeOfficialRedirectHandler())
        open_fn = safe_opener.open
    last_err = None

    for attempt in range(1, max_attempts + 1):
        try:
            with open_fn(req, timeout=timeout_seconds) as resp:
                status = getattr(resp, "status", 200)
                if status == 304:
                    return FetchOutcome(
                        source_id=source_id,
                        status_code=304,
                        not_modified=True,
                        body=None,
                        etag=resp.headers.get("ETag") or prev_etag,
                        last_modified=resp.headers.get("Last-Modified") or prev_last_modified,
                        sha256=None,
                        health_status="VERIFIED_PUBLIC_SOURCE",
                        attempts=attempt,
                    )
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    return FetchOutcome(
                        source_id=source_id,
                        status_code=status,
                        not_modified=False,
                        body=None,
                        etag=prev_etag,
                        last_modified=prev_last_modified,
                        sha256=None,
                        health_status="PARSING_ERROR",
                        error_message=f"Download exceeded bounded max_bytes ({max_bytes})",
                        attempts=attempt,
                    )
                sha = hashlib.sha256(raw).hexdigest()
                return FetchOutcome(
                    source_id=source_id,
                    status_code=status,
                    not_modified=False,
                    body=raw,
                    etag=resp.headers.get("ETag"),
                    last_modified=resp.headers.get("Last-Modified"),
                    sha256=sha,
                    health_status="VERIFIED_PUBLIC_SOURCE" if raw else "TEMPORARILY_UNAVAILABLE",
                    error_message=None if raw else "Unexpected empty response body",
                    attempts=attempt,
                    final_url=resp.geturl() if hasattr(resp, "geturl") else None,
                )
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return FetchOutcome(
                    source_id=source_id, status_code=304, not_modified=True, body=None,
                    etag=prev_etag, last_modified=prev_last_modified, sha256=None,
                    health_status="VERIFIED_PUBLIC_SOURCE", attempts=attempt,
                )
            if exc.code in (403, 401):
                return FetchOutcome(
                    source_id=source_id, status_code=exc.code, not_modified=False, body=None,
                    etag=prev_etag, last_modified=prev_last_modified, sha256=None,
                    health_status="ACCESS_RESTRICTED", error_message=f"HTTP {exc.code}", attempts=attempt,
                )
            last_err = f"HTTP {exc.code}"
            if exc.code in (404, 410):
                return FetchOutcome(
                    source_id=source_id, status_code=exc.code, not_modified=False, body=None,
                    etag=prev_etag, last_modified=prev_last_modified, sha256=None,
                    health_status="TEMPORARILY_UNAVAILABLE", error_message=last_err, attempts=attempt,
                )
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if "CERTIFICATE_VERIFY_FAILED" in last_err:
                return FetchOutcome(
                    source_id=source_id, status_code=None, not_modified=False, body=None,
                    etag=prev_etag, last_modified=prev_last_modified, sha256=None,
                    health_status="ACCESS_RESTRICTED", error_message=last_err[:180], attempts=attempt,
                )

        if attempt < max_attempts:
            sleep_fn(compute_backoff_delay(attempt))

    return FetchOutcome(
        source_id=source_id,
        status_code=None,
        not_modified=False,
        body=None,
        etag=prev_etag,
        last_modified=prev_last_modified,
        sha256=None,
        health_status="TEMPORARILY_UNAVAILABLE",
        error_message=last_err,
        attempts=max_attempts,
    )


def detect_snapshot_changes(
    previous_snapshot: dict[str, Any],
    next_snapshot: dict[str, Any],
    detected_at_utc: str | None = None,
) -> list[ChangeEvent]:
    ts = detected_at_utc or datetime.now(timezone.utc).isoformat()
    events: list[ChangeEvent] = []

    def eid(kind: str, ann_id: str, pos_id: str | None, tag: str) -> str:
        raw = f"{kind}|{ann_id}|{pos_id or ''}|{tag}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]

    prev_anns = {a["id"]: a for a in previous_snapshot.get("announcements", [])}
    next_anns = {a["id"]: a for a in next_snapshot.get("announcements", [])}

    for aid, na in next_anns.items():
        # Discovery-only documents must not create actionable job notifications.
        if na.get("stage58ListingOnly") is True:
            continue
        pa = prev_anns.get(aid)
        ev_url = na.get("officialAnnouncementUrl") or na.get("originalDocumentUrl") or ""
        if pa is None:
            ann_type = na.get("announcementType") or na.get("announcement_type") or "NEW_RECRUITMENT"
            if ann_type in ("UNRELATED_NEWS", "GENERAL_INFORMATION"):
                continue
            if ann_type in SUBSEQUENT_NOTICE_TYPES:
                ctype = ann_type if ann_type in UPDATE_NOTIFICATION_TYPES else "NOTICE_RECORDED"
                if ctype == "NOTICE_RECORDED":
                    continue
            else:
                ctype = "NEW_ANNOUNCEMENT"
            events.append(ChangeEvent(
                event_id=eid(ctype, aid, None, str(na.get("title", ""))),
                source_id=na.get("sourceId", "unknown"),
                announcement_id=aid,
                position_id=None,
                change_type=ctype,
                previous_value=None,
                new_value={"title": na.get("title"), "deadline": na.get("applicationDeadlineIso"), "announcementType": ann_type},
                official_evidence=ev_url,
                detected_at_utc=ts,
            ))
            continue

        if not pa.get("isCancelled") and na.get("isCancelled"):
            events.append(ChangeEvent(
                event_id=eid("CANCELLED", aid, None, "cancelled"),
                source_id=na.get("sourceId", "unknown"),
                announcement_id=aid,
                position_id=None,
                change_type="CANCELLED",
                previous_value=False,
                new_value=True,
                official_evidence=ev_url,
                detected_at_utc=ts,
            ))
        if pa.get("title") != na.get("title"):
            events.append(ChangeEvent(
                event_id=eid("CORRECTION", aid, None, f"title:{na.get('revisionNumber', 1)}"),
                source_id=na.get("sourceId", "unknown"),
                announcement_id=aid,
                position_id=None,
                change_type="CORRECTION",
                previous_value=pa.get("title"),
                new_value=na.get("title"),
                official_evidence=ev_url,
                detected_at_utc=ts,
            ))
        old_dl = pa.get("applicationDeadlineIso")
        new_dl = na.get("applicationDeadlineIso")
        if old_dl != new_dl and (old_dl or new_dl):
            ctype = "DEADLINE_EXTENSION" if (old_dl and new_dl and new_dl > old_dl) else "CORRECTION"
            events.append(ChangeEvent(
                event_id=eid(ctype, aid, None, f"{old_dl}->{new_dl}"),
                source_id=na.get("sourceId", "unknown"),
                announcement_id=aid,
                position_id=None,
                change_type=ctype,
                previous_value=old_dl,
                new_value=new_dl,
                official_evidence=ev_url,
                detected_at_utc=ts,
            ))

    prev_pos = {p["id"]: p for p in previous_snapshot.get("positions", [])}
    next_pos = {p["id"]: p for p in next_snapshot.get("positions", [])}

    for pid, np in next_pos.items():
        pp = prev_pos.get(pid)
        aid = np.get("announcementId", "")
        ev_url = np.get("originalDocumentUrl") or ""
        if pp is None:
            events.append(ChangeEvent(
                event_id=eid("NEW_POSITION", aid, pid, str(np.get("positionCode", ""))),
                source_id=next_anns.get(aid, {}).get("sourceId", "unknown"),
                announcement_id=aid,
                position_id=pid,
                change_type="NEW_POSITION",
                previous_value=None,
                new_value={"title": np.get("positionTitle"), "vacancies": np.get("vacancyCount")},
                official_evidence=ev_url,
                detected_at_utc=ts,
            ))
            continue
        if pp.get("vacancyCount") != np.get("vacancyCount"):
            events.append(ChangeEvent(
                event_id=eid("VACANCY_CHANGE", aid, pid, f"{pp.get('vacancyCount')}->{np.get('vacancyCount')}"),
                source_id=next_anns.get(aid, {}).get("sourceId", "unknown"),
                announcement_id=aid,
                position_id=pid,
                change_type="VACANCY_CHANGE",
                previous_value=pp.get("vacancyCount"),
                new_value=np.get("vacancyCount"),
                official_evidence=ev_url,
                detected_at_utc=ts,
            ))
        old_qc = sorted(str(x) for x in (pp.get("qualificationCodes") or []))
        new_qc = sorted(str(x) for x in (np.get("qualificationCodes") or []))
        if old_qc != new_qc:
            events.append(ChangeEvent(
                event_id=eid("QUALIFICATION_CHANGE", aid, pid, ",".join(new_qc)),
                source_id=next_anns.get(aid, {}).get("sourceId", "unknown"),
                announcement_id=aid,
                position_id=pid,
                change_type="QUALIFICATION_CHANGE",
                previous_value=old_qc,
                new_value=new_qc,
                official_evidence=ev_url,
                detected_at_utc=ts,
            ))

    return events


def append_structured_log(event: dict[str, Any], max_lines: int = 500) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    banned = {"tckn", "birthDate", "birth_date", "kpssScore", "kpss_score", "password", "token", "secret", "private_key"}
    sanitized = {k: v for k, v in event.items() if k not in banned}
    lines = []
    if LOG_PATH.exists():
        lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    lines.append(json.dumps(sanitized, ensure_ascii=False))
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    LOG_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def validate_snapshot_for_publication(
    snapshot: dict[str, Any],
    previous_snapshot: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    anns = snapshot.get("announcements")
    pos = snapshot.get("positions")
    if not isinstance(anns, list) or not isinstance(pos, list):
        return False, ["Invalid snapshot structure: announcements/positions must be lists"]
    if len(anns) == 0 or len(pos) == 0:
        reasons.append("Unexpected empty snapshot: announcements or positions count is 0")
    if previous_snapshot:
        prev_pos = len(previous_snapshot.get("positions", []))
        if prev_pos >= 100 and len(pos) < int(prev_pos * 0.5):
            reasons.append(f"Suspicious drop in positions: {prev_pos} -> {len(pos)} (quarantined)")
    seen_pos = set()
    dups = 0
    for p in pos:
        pid = p.get("id")
        if not pid:
            reasons.append("Position missing stable id")
            continue
        if pid in seen_pos:
            dups += 1
        seen_pos.add(pid)
    if dups > 0:
        reasons.append(f"Duplicate position ids detected: {dups}")
    return (len(reasons) == 0), reasons


def validate_specialized_record(record: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if not record.get("id") or not record.get("source_id"):
        reasons.append("Missing required id or source_id")
    emp_cls = str(record.get("employment_classification", "")).upper()
    if emp_cls == "BELEDIYE_SIRKETI_CALISANI" and record.get("is_civil_servant") is True:
        reasons.append("Municipal company employee cannot be classified as civil servant")
    if emp_cls in ("TYP_KATILIMCISI", "IUP_KATILIMCISI") and record.get("is_permanent_public_employment") is True:
        reasons.append("TYP/IUP participation cannot be classified as permanent public employment")
    if record.get("kpss_required") is None and record.get("is_kpss_free") is True:
        if not record.get("kpss_free_officially_verified"):
            reasons.append("Missing KPSS data cannot be marked KPSS-free without official verification")
    banned_medical = {"medical_report", "diagnosis", "xray", "eye_report_image"}
    if any(k in record for k in banned_medical):
        reasons.append("Medical records or diagnostic fields are strictly prohibited")
    return (len(reasons) == 0), reasons


def deduplicate_cross_source_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for rec in records:
        key = (
            str(rec.get("institution", "")).strip().lower(),
            str(rec.get("canonical_title", rec.get("title", ""))).strip().lower(),
            str(rec.get("position_key", rec.get("id", ""))).strip().lower(),
        )
        src_ref = {"source_id": rec.get("source_id"), "url": rec.get("source_url")}
        if key not in merged:
            copy_rec = dict(rec)
            existing_refs = list(copy_rec.get("source_refs") or [])
            if src_ref["source_id"] and src_ref not in existing_refs:
                existing_refs.append(src_ref)
            copy_rec["source_refs"] = existing_refs
            merged[key] = copy_rec
        else:
            existing_refs = merged[key].setdefault("source_refs", [])
            if src_ref["source_id"] and src_ref not in existing_refs:
                existing_refs.append(src_ref)
    return list(merged.values())


def load_monitor_state(state_path: Path = STATE_PATH) -> dict[str, Any]:
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("sources", {})
                data.setdefault("last_good_snapshot_version", 0)
                return data
        except Exception:
            pass
    return {"sources": {}, "last_run_utc": None, "last_good_snapshot_version": 0, "last_content_sha256": None}


def save_monitor_state(state: dict[str, Any], state_path: Path = STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(state_path)


def _is_source_due(source_cfg: dict[str, Any], source_state: dict[str, Any], now_utc: datetime, force: bool = False) -> bool:
    if force:
        return True
    last_checked = source_state.get("last_checked_utc")
    if not last_checked:
        return True
    try:
        prev_dt = datetime.fromisoformat(last_checked.replace("Z", "+00:00"))
        if prev_dt.tzinfo is None:
            prev_dt = prev_dt.replace(tzinfo=timezone.utc)
        elapsed_min = (now_utc - prev_dt).total_seconds() / 60.0
        interval = float(source_cfg.get("target_interval_minutes", 60))
        return elapsed_min >= interval
    except Exception:
        return True


def _normalize_announcement_for_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    raw_sid = raw.get("source_id") or raw.get("sourceId") or "unknown"
    canon_sid = canonical_source_id(raw_sid)
    url = raw.get("official_announcement_url") if "official_announcement_url" in raw else raw.get("officialAnnouncementUrl")
    title = raw.get("title") or ""
    lifecycle = raw.get("lifecycle_state") or raw.get("lifecycleState") or "DATE_UNKNOWN"
    cls = classify_announcement(title, lifecycle_state=lifecycle)
    ann_type = raw.get("announcement_type") or raw.get("announcementType") or cls["announcement_type"]
    refs = list(raw.get("source_references") or raw.get("sourceReferences") or [])
    if url and url not in refs:
        refs.append(url)
    src_ids = list(dict.fromkeys([*(raw.get("source_ids") or raw.get("sourceIds") or []), raw_sid]))
    orig_pub = raw.get("original_publication_date_iso") or raw.get("publication_date_iso") or raw.get("publicationDateIso")
    u_cls = _classify_universal(
        title=title,
        institution=raw.get("official_institution") or raw.get("officialInstitution") or "",
        source_id=canon_sid,
        body_snippet=str(raw.get("summary") or "")[:1200],
        app_start=raw.get("application_start_date_iso") if "application_start_date_iso" in raw else raw.get("applicationStartDateIso"),
        app_end=raw.get("application_deadline_iso") if "application_deadline_iso" in raw else raw.get("applicationDeadlineIso"),
        explicit_campaign_state="CANCELLED" if bool(raw.get("is_cancelled", raw.get("isCancelled", False))) else raw.get("campaignState"),
        url=str(url or ""),
        official_documents=[
            str(u) for u in (
                raw.get("original_document_url") or raw.get("originalDocumentUrl"),
                raw.get("guidePdfUrl"),
                raw.get("quotaPdfUrl"),
            ) if u
        ],
        application_instructions=str(raw.get("applicationInstructions") or raw.get("applicationChannel") or ""),
        eligibility_requirements=str(raw.get("eligibilityRequirements") or ""),
        quota=int(raw["totalQuota"]) if raw.get("totalQuota") is not None else None,
        parent_announcement_id=(
            raw.get("parent_announcement_id")
            or raw.get("parentAnnouncementId")
            or raw.get("linked_recruitment_id")
            or raw.get("linkedRecruitmentId")
        ),
    )
    linked_id = (
        raw.get("linked_recruitment_id")
        or raw.get("linkedRecruitmentId")
        or raw.get("parent_announcement_id")
        or raw.get("parentAnnouncementId")
    )
    parent_id = (
        raw.get("parent_announcement_id")
        if "parent_announcement_id" in raw
        else (raw.get("parentAnnouncementId") if "parentAnnouncementId" in raw else linked_id)
    )
    out = {
        "id": raw["id"],
        "sourceId": canon_sid,
        "sourceIds": src_ids,
        "institutionId": raw.get("institutionId") or u_cls["institutionId"],
        "officialInstitution": raw.get("official_institution") or raw.get("officialInstitution") or u_cls["officialInstitution"],
        "title": title,
        "category": raw.get("category") or "AKADEMIK_DIGER",
        "listingKind": raw.get("listing_kind") or raw.get("listingKind") or cls["legacy_listing_kind"],
        "announcementType": u_cls["announcementType"] if u_cls["isExcludedNonRecruitment"] else ann_type,
        "employmentType": raw.get("employmentType") or u_cls["employmentType"],
        "recruitmentMethod": raw.get("recruitmentMethod") or u_cls["recruitmentMethod"],
        "announcementEvent": u_cls["announcementEvent"] if u_cls["isExcludedNonRecruitment"] else (raw.get("announcementEvent") or u_cls["announcementEvent"]),
        "universalCategory": raw.get("universalCategory") or u_cls["universalCategory"],
        "triageDisposition": raw.get("triageDisposition") or u_cls["triageDisposition"],
        "quarantineReason": raw.get("quarantineReason") if "quarantineReason" in raw else u_cls["quarantineReason"],
        "classificationEvidence": raw.get("classificationEvidence") or u_cls["classificationEvidence"],
        "classificationRulesVersion": CLASSIFICATION_RULES_VERSION,
        "campaignState": u_cls["campaignState"] if u_cls["isExcludedNonRecruitment"] else (raw.get("campaignState") or u_cls["campaignState"]),
        "campaignId": raw.get("campaignId") or parent_id or linked_id or raw["id"],
        "parentAnnouncementId": parent_id,
        "notifyPolicy": raw.get("notify_policy") or raw.get("notifyPolicy") or ("OPPORTUNITY" if u_cls["canNotifyNewOpportunity"] else cls["notify_policy"]),
        "publicationDateIso": orig_pub,
        "originalPublicationDateIso": orig_pub,
        "lastModificationDateIso": raw.get("last_modification_date_iso") or raw.get("lastModificationDateIso"),
        "firstDiscoveryDateIso": raw.get("first_discovery_date_iso") or raw.get("firstDiscoveryDateIso"),
        "applicationStartDateIso": raw.get("application_start_date_iso") if "application_start_date_iso" in raw else raw.get("applicationStartDateIso"),
        "applicationDeadlineIso": raw.get("application_deadline_iso") if "application_deadline_iso" in raw else raw.get("applicationDeadlineIso"),
        "deadlineTimeVerified": bool(raw.get("deadline_time_verified", raw.get("deadlineTimeVerified", False))),
        "applicationInstructions": raw.get("applicationInstructions"),
        "selectionDateIso": raw.get("selection_date_iso") if "selection_date_iso" in raw else raw.get("selectionDateIso"),
        "examDateIso": raw.get("exam_date_iso") if "exam_date_iso" in raw else raw.get("examDateIso"),
        "resultDateIso": raw.get("result_date_iso") if "result_date_iso" in raw else raw.get("resultDateIso"),
        "officialReferenceNumber": raw.get("official_reference_number") if "official_reference_number" in raw else raw.get("officialReferenceNumber"),
        "officialDocumentId": raw.get("official_document_id") if "official_document_id" in raw else raw.get("officialDocumentId"),
        "eventIdentityStatus": raw.get("eventIdentityStatus"),
        "identityConflictPartnerIds": raw.get("identityConflictPartnerIds"),
        "identityConflictReason": raw.get("identityConflictReason"),
        "lifecycleState": "CANCELLED" if bool(raw.get("is_cancelled", raw.get("isCancelled", False))) else lifecycle,
        "officialAnnouncementUrl": url,
        "officialApplicationUrl": raw.get("official_application_url") if "official_application_url" in raw else raw.get("officialApplicationUrl"),
        "originalDocumentUrl": raw.get("original_document_url") if "original_document_url" in raw else raw.get("originalDocumentUrl"),
        "sourceReferences": list(dict.fromkeys(refs)),
        "linkedRecruitmentId": linked_id,
        "verificationStatus": raw.get("verification_status") or raw.get("verificationStatus") or "VERIFIED",
        "lastVerifiedIso": raw.get("last_verified_iso") or raw.get("lastVerifiedIso"),
        "revisionNumber": int(raw.get("revision_number", raw.get("revisionNumber", 1))),
        "isCancelled": bool(raw.get("is_cancelled", raw.get("isCancelled", False))),
        "isTestData": bool(raw.get("is_test_data", raw.get("isTestData", False))),
    }
    out["canonicalDedupKey"] = raw.get("canonical_dedup_key") or raw.get("canonicalDedupKey") or canonical_recruitment_key(out)
    return out


def _load_snapshot_gz(path: Path) -> dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def _save_snapshot_gz(snapshot: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(path)


def run_collection_cycle(
    schedule_path: Path = SCHEDULE_PATH,
    state_path: Path = STATE_PATH,
    baseline_snapshot_gz: Path = BASELINE_SNAPSHOT_GZ,
    output_snapshot_gz: Path = LATEST_GOOD_SNAPSHOT_GZ,
    lock_path: Path = LOCK_PATH,
    summary_path: Path = LAST_RUN_SUMMARY_PATH,
    opener: Callable[..., Any] | None = None,
    adapter_runner: Callable[..., dict[str, Any]] | None = None,
    source_ids_filter: set[str] | None = None,
    force: bool = False,
    polite_delay_s: float = 0.25,
    max_items_per_source: int = 40,
    max_detail_fetches: int = 8,
    sleep_fn: Callable[[float], None] = time.sleep,
    apply_reconciliation: bool = True,
    reconcile_include_verified: bool | None = None,
) -> dict[str, Any]:
    """
    Gerçek üretim toplama döngüsü:
    - Süresi gelen her kaynağı koşullu HTTP (ETag/Last-Modified/SHA-256) ile yoklar.
    - Değişiklik algılanırsa veya ilk kez kontrol ediliyorsa adaptörü çalıştırır.
    - Doğrulanmış yeni kayıtları son iyi snapshot ile BİRLEŞTİRİR; hatalı kaynak eski veriyi silmez.
    - Değişiklik varsa `snapshotVersion` değerini monotonik artırır; yoksa eski sürümü ve zaman damgalarını korur.
    """
    with ExecutionLock(lock_path):
        now_utc = datetime.now(timezone.utc)
        now_utc_iso = now_utc.isoformat()
        now_tr_iso = now_istanbul_iso()
        schedule = json.loads(schedule_path.read_text(encoding="utf-8"))
        state = load_monitor_state(state_path)
        prev_snapshot_path = output_snapshot_gz if output_snapshot_gz.exists() else baseline_snapshot_gz
        previous_snapshot = _load_snapshot_gz(prev_snapshot_path) if prev_snapshot_path.exists() else {
            "schemaVersion": 1,
            "snapshotVersion": 1,
            "generatedAtIso": now_tr_iso,
            "timezone": "Europe/Istanbul",
            "announcements": [],
            "positions": [],
            "qualificationCodes": [],
            "graduationPrograms": [],
            "sourceDocuments": [],
        }

        from collector.official_notices import BUILD, discover_results, official_osym_url
        build = {"stage": BUILD, "commit": os.environ.get("GITHUB_SHA", "")}
        if not re.fullmatch(r"[a-f0-9]{40}", build["commit"]):
            build["commit"] = None
        state["collectorBuild"] = build
        notices = {n["id"]: n for n in previous_snapshot.get("officialNotices", [])}
        prev_content_sha = canonical_content_sha256(previous_snapshot)
        prev_version = max(
            int(previous_snapshot.get("snapshotVersion", 1)),
            int(state.get("last_good_snapshot_version", 0)),
        )

        # Mevcut kayıtları kaynak bazlı koruyarak kopyala
        merged_anns: dict[str, dict[str, Any]] = {
            a["id"]: copy.deepcopy(a) for a in previous_snapshot.get("announcements", [])
        }
        merged_pos: dict[str, dict[str, Any]] = {
            p["id"]: copy.deepcopy(p) for p in previous_snapshot.get("positions", [])
        }

        tombstones: set[str] = set(state.get("excluded_invalid_ids") or [])
        sources_list = list(schedule.get("sources", []))
        canonical_endpoints: dict[str, str] = {}
        for _sc in sources_list:
            _sid = _sc["id"]
            if _sid == canonical_source_id(_sid) and _sc.get("endpoint"):
                canonical_endpoints[_sid] = str(_sc["endpoint"]).rstrip("/")

        due_count = 0
        checked_count = 0
        fetch_calls = 0
        not_modified_count = 0
        failed_sources: list[str] = []
        restricted_sources: list[str] = []
        quarantined_records: list[dict[str, Any]] = []
        source_reports: list[dict[str, Any]] = []
        new_or_updated_sources: list[str] = []
        run_adapter = adapter_runner or run_source_adapter
        # The existing 31-source schedule keeps a single İŞKUR nationwide health slot,
        # with the worker and civil-service portals independently reported underneath it.
        stage58_enabled = any(sc["id"] == "iskur_kurum_disi" for sc in sources_list) and (
            not source_ids_filter or "iskur_kurum_disi" in source_ids_filter)
        stage58_queue = None
        if stage58_enabled:
            from collector.stage58 import load_queue, register_listing, is_stage58_listing
            stage58_queue = load_queue(state_path)
            # Cold cache recovery from last-good listing evidence, not from guessed vacancies.
            for ann in merged_anns.values():
                if is_stage58_listing(ann) and ann["id"] not in stage58_queue.items:
                    register_listing(stage58_queue, dict(ann))

        # The archive is validation-only; it never becomes a production baseline.
        sbb_archive_path = state_path.parent / "stage63_sbb_validation_archive.json"
        pending_sbb_archive = None
        for idx, s_cfg in enumerate(sources_list):
            sid = s_cfg["id"]
            if source_ids_filter and sid not in source_ids_filter:
                continue
            canon_sid = canonical_source_id(sid)
            endpoint_norm = str(s_cfg.get("endpoint") or "").rstrip("/")
            # Aynı uç noktayı paylaşan takma kaynaklar (ör. osym_amendments/osym_catalog) kanonik kaynak zaten plandaysa yeniden taranmaz
            if canon_sid != sid and canonical_endpoints.get(canon_sid) == endpoint_norm:
                if not source_ids_filter or canon_sid in source_ids_filter:
                    source_reports.append({
                        "source_id": sid,
                        "canonical_source_id": canon_sid,
                        "action": "SKIPPED_DUPLICATE_ALIAS_ENDPOINT",
                    })
                    continue
            s_state = state["sources"].setdefault(sid, {})
            if not _is_source_due(s_cfg, s_state, now_utc, force=force):
                continue
            due_count += 1
            endpoint = s_cfg["endpoint"]
            if sid == "iskur_kurum_disi" and stage58_queue is not None:
                from collector.stage58 import sync_portals
                portals = sync_portals(stage58_queue, now_utc, opener=opener)
                complete = all(p.get("complete") for p in portals.values())
                accessible = any(p.get("ok") for p in portals.values())
                restricted = not accessible and any(p.get("root_http_status") in (401, 403, 429) for p in portals.values())
                s_state.update({
                    "last_checked_utc": now_utc_iso, "stale": not complete,
                    "accessibility_status": "VERIFIED_PUBLIC_SOURCE" if accessible else (
                        "ACCESS_RESTRICTED" if restricted else "TEMPORARILY_UNAVAILABLE"),
                    "position_import_capability": "LISTING_DISCOVERY_ONLY",
                    "records_discovered": sum(p.get("acceptedListings", 0) for p in portals.values()),
                    "positions_extracted": 0,
                    "consecutive_failures": 0 if complete else int(s_state.get("consecutive_failures", 0)) + 1,
                })
                if complete:
                    s_state["last_success_utc"] = now_utc_iso
                    s_state["last_content_verified_iso"] = now_tr_iso
                    s_state["last_error"] = None
                else:
                    s_state["last_error"] = "INCOMPLETE_NATIONWIDE_SCAN"
                    (restricted_sources if restricted else failed_sources).append(sid)
                checked_count += 1
                state.setdefault("stage58", {})["portals"] = portals
                source_reports.append({"source_id": sid, "action": "STAGE58_NATIONWIDE_SCAN",
                                       "complete": complete, "portals": portals})
                continue
            if sid == "sbb_kamuilan":
                from collector.sbb_adapter import parse_sbb_listing, trusted_root, is_sbb_listing
                # Always fetch the public timeline: conditional validators cannot
                # prove completeness of a previously failed or partial extraction.
                fetch_calls += 1
                outcome = fetch_conditional(sid, endpoint, max_attempts=1,
                    max_bytes=4*1024*1024, opener=opener, sleep_fn=sleep_fn)
                checked_count += 1
                coverage = {"complete": False, "expectedListings": None, "parsedRows": 0,
                            "acceptedRows": 0, "uniqueListingGroups": 0, "rejectedRows": 0}
                accessible = False
                restricted = outcome.health_status == "ACCESS_RESTRICTED" or outcome.status_code in (401, 403, 429)
                error = outcome.error_message or "SBB_LISTING_UNAVAILABLE"
                accepted = 0
                if outcome.status_code == 200 and outcome.body and trusted_root(outcome.final_url or endpoint):
                    result = parse_sbb_listing(outcome.body.decode("utf-8-sig", errors="replace"), now_utc)
                    coverage = result["coverage"]
                    accessible = result["accessibility_status"] == "VERIFIED_PUBLIC_SOURCE"
                    error = result["error"]
                    for ann in result["announcements"]:
                        if not is_sbb_listing(ann) or ann["id"] in tombstones:
                            continue
                        old = merged_anns.get(ann["id"])
                        if old:
                            ann["firstDiscoveryDateIso"] = old.get("firstDiscoveryDateIso") or ann["firstDiscoveryDateIso"]
                            ann["revisionNumber"] = int(old.get("revisionNumber", 1))
                        merged_anns[ann["id"]] = ann
                        accepted += 1
                    if accepted != coverage["uniqueListingGroups"]:
                        coverage["complete"] = False
                        error = "SBB_LISTING_IMPORT_INCOMPLETE"
                coverage["importedListingGroups"] = accepted
                complete = bool(coverage["complete"])
                s_state.update({
                    "last_checked_utc": now_utc_iso, "last_http_status": outcome.status_code,
                    "stale": not complete, "accessibility_status": "VERIFIED_PUBLIC_SOURCE" if accessible else (
                        "ACCESS_RESTRICTED" if restricted else "TEMPORARILY_UNAVAILABLE"),
                    "position_import_capability": "LISTING_DISCOVERY_ONLY" if accessible else "UNAVAILABLE",
                    "records_discovered": accepted, "positions_extracted": 0, "sbbCoverage": coverage,
                    "consecutive_failures": 0 if complete else int(s_state.get("consecutive_failures", 0)) + 1,
                    "last_error": None if complete else error,
                })
                if complete:
                    s_state["last_success_utc"] = now_utc_iso
                    s_state["last_content_verified_iso"] = now_tr_iso
                else:
                    (restricted_sources if restricted else failed_sources).append(sid)
                if not complete:
                    from collector.sbb_owner_capture import load_envelope, validate_envelope, read_accepted_archive
                    evidence_path = os.environ.get("LIYAKAT_SBB_OWNER_EVIDENCE_PATH")
                    owner = {"complete": False, "fresh": False, "status": "NO_OWNER_CAPTURE"}
                    if evidence_path:
                        try:
                            envelope = load_envelope(evidence_path)
                            rows, owner = validate_envelope(envelope, now_utc,
                                previous=s_state.get("lastAcceptedOwnerCapture"),
                                direct_success=s_state.get("last_success_utc"))
                            owner.update(fresh=True, status="OWNER_CAPTURE_ACCEPTED",
                                         importedListingGroups=0, preservedDirectGroups=0)
                            for ann in rows:
                                if ann["id"] in tombstones:
                                    owner["complete"] = False
                                    continue
                                old = merged_anns.get(ann["id"])
                                if old and old.get("sbbEvidenceOrigin") != "OWNER_CAPTURE_REVIEW_REQUIRED":
                                    owner["preservedDirectGroups"] += 1
                                    continue
                                if old:
                                    ann["firstDiscoveryDateIso"] = old.get("firstDiscoveryDateIso") or ann["firstDiscoveryDateIso"]
                                    ann["revisionNumber"] = int(old.get("revisionNumber", 1))
                                merged_anns[ann["id"]] = ann
                                owner["importedListingGroups"] += 1
                            if owner["importedListingGroups"]:
                                new_or_updated_sources.append(sid)
                            if owner["complete"] and state.get("stage61Scope") == "validation":
                                pending_sbb_archive = (envelope, {a["id"] for a in rows})
                        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
                            owner = {"complete": False, "fresh": False, "status": "OWNER_CAPTURE_REJECTED"}
                    if not owner.get("fresh") and state.get("stage61Scope") == "validation":
                        try:
                            # Archive recovery is independent of a changed signed baseline.
                            # Only locally validated archives qualify; incoming stale feed
                            # is never used to create the archive.
                            rows, archive = read_accepted_archive(sbb_archive_path, now_utc,
                                previous=s_state.get("lastAcceptedOwnerCapture"),
                                direct_success=s_state.get("last_success_utc"))
                            archive["restoredListingGroups"] = 0
                            for ann in rows:
                                if ann["id"] in tombstones or ann["id"] in merged_anns:
                                    continue
                                merged_anns[ann["id"]] = ann
                                archive["restoredListingGroups"] += 1
                            coverage["acceptedArchive"] = archive
                        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
                            coverage["acceptedArchive"] = {"status": "NO_USABLE_VALIDATION_ARCHIVE", "fresh": False}
                    coverage["ownerCapture"] = owner
                    coverage["retainedListingGroups"] = sum(
                        1 for a in merged_anns.values() if is_sbb_listing(a))
                if accepted:
                    new_or_updated_sources.append(sid)
                source_reports.append({"source_id": sid, "action": "STAGE62_SBB_TIMELINE_SCAN",
                                       "http_status": outcome.status_code, "coverage": coverage,
                                       "error": None if complete else error})
                continue
            # Sunucu-içi alt beslemeler (ör. mevzuat, HMB genelge, ÖSYM katalog): yalnızca erişim/değişiklik kontrolü
            # Validators are scoped to the URL actually fetched. Legacy cache entries
            # have no endpoint identity; do a fresh observation before reusing them.
            endpoint_changed = s_state.get("validator_endpoint") != endpoint
            need_fresh_body = (endpoint_changed or bool(s_state.get("stale"))
                               or (sid == "osym" and not s_state.get("official_notices_scanned_v1")))
            if endpoint_changed:
                s_state.pop("etag", None)
                s_state.pop("last_modified", None)
                s_state.pop("content_sha256", None)
                s_state.pop("official_notices_scanned_v1", None)
            fetch_calls += 1
            outcome = fetch_conditional(
                source_id=sid,
                url=endpoint,
                prev_etag=None if need_fresh_body else s_state.get("etag"),
                prev_last_modified=None if need_fresh_body else s_state.get("last_modified"),
                timeout_seconds=int(schedule.get("free_tier_budget_guards", {}).get("request_timeout_seconds", 20)),
                max_attempts=2,
                opener=opener,
                sleep_fn=sleep_fn,
            )
            checked_count += 1
            s_state["last_checked_utc"] = now_utc_iso
            s_state["last_http_status"] = outcome.status_code

            if outcome.not_modified and need_fresh_body:
                # A 304 without a matching local observation cannot prove freshness.
                s_state["stale"] = True
                s_state["last_error"] = "UNEXPECTED_304_WITHOUT_ENDPOINT_BASELINE"
                failed_sources.append(sid)
                source_reports.append({"source_id": sid, "action": "FAILED_PRESERVED_PREVIOUS",
                                       "error": s_state["last_error"], "http_status": 304})
                continue
            if outcome.not_modified:
                not_modified_count += 1
                s_state["last_success_utc"] = now_utc_iso
                s_state["consecutive_failures"] = 0
                s_state["accessibility_status"] = "VERIFIED_PUBLIC_SOURCE"
                s_state["stale"] = bool(s_state.get("stale"))
                source_reports.append({"source_id": sid, "action": "NOT_MODIFIED_304", "http_status": 304})
                continue

            if outcome.body is None:
                s_state["consecutive_failures"] = int(s_state.get("consecutive_failures", 0)) + 1
                s_state["last_error"] = outcome.error_message
                s_state["accessibility_status"] = outcome.health_status
                s_state["stale"] = True
                if outcome.health_status == "ACCESS_RESTRICTED":
                    restricted_sources.append(sid)
                else:
                    failed_sources.append(sid)
                source_reports.append({
                    "source_id": sid,
                    "action": "FAILED_PRESERVED_PREVIOUS",
                    "status": outcome.health_status,
                    "error": outcome.error_message,
                })
                continue

            # Gövde alındı — SHA-256 değiştiyse veya daha önce başarılı ilan çıkarımı yoksa adaptörü çalıştır
            s_state["validator_endpoint"] = endpoint
            s_state["etag"] = outcome.etag or s_state.get("etag")
            s_state["last_modified"] = outcome.last_modified or s_state.get("last_modified")
            s_state["last_success_utc"] = now_utc_iso
            s_state["consecutive_failures"] = 0
            s_state["last_error"] = None
            s_state["stale"] = False

            prev_sha = s_state.get("content_sha256")
            body_changed = (prev_sha != outcome.sha256)
            s_state["content_sha256"] = outcome.sha256

            if sid == "osym" and outcome.status_code == 200 and official_osym_url(outcome.final_url):
                for notice in discover_results(outcome.body.decode("utf-8", errors="replace"), outcome.final_url, now_utc_iso):
                    notices.setdefault(notice["id"], notice)
                s_state["official_notices_scanned_v1"] = True

            if not body_changed and not force and s_state.get("last_content_verified_iso"):
                not_modified_count += 1
                source_reports.append({"source_id": sid, "action": "CONTENT_HASH_UNCHANGED", "http_status": outcome.status_code})
                continue

            # Aşama 5.2-final: Yeni yayımlanmış yerleştirme sonuçlarını (ör. KPSS-2026/2) otomatik keşfet
            try:
                from collector.historical_discovery import (
                    discover_institutional_aggregate_results,
                    discover_osym_result_candidates,
                )
                decoded_body = outcome.body.decode("utf-8", errors="replace")
                if sid == "osym":
                    known_periods = set(state.get("archived_historical_periods") or [
                        "KPSS-2026/1", "KPSS-2025/2", "KPSS-2025/1",
                        "KPSS-2024/2", "KPSS-2024/1", "KPSS-2023/2",
                        "KPSS-2023/1", "KPSS-2022/2", "KPSS-2022/1",
                    ])
                    hist_cands = discover_osym_result_candidates(decoded_body, base_url=endpoint, already_archived_periods=known_periods)
                    if hist_cands:
                        state.setdefault("discovered_historical_results", [])
                        existing_urls = {x.get("url") for x in state["discovered_historical_results"]}
                        for hc in hist_cands:
                            if hc["url"] not in existing_urls:
                                state["discovered_historical_results"].append(hc)
                elif sid in ("adalet", "diyanet", "yok", "saglik", "pa", "msb", "jandarma", "sg", "iskur", "yerelyonetimler"):
                    inst_cands = discover_institutional_aggregate_results(sid, decoded_body, base_url=endpoint)
                    if inst_cands:
                        existing_urls = {x.get("url") for x in state.setdefault("discovered_institutional_results", [])}
                        for ic in inst_cands[:10]:
                            if ic["url"] not in existing_urls:
                                state["discovered_institutional_results"].append(ic)
            except Exception:
                pass

            if polite_delay_s > 0 and idx > 0:
                sleep_fn(polite_delay_s)

            # Gerçek kaynak adaptörünü çalıştır (sadece duyuru/pozisyon çıkarabilen kaynaklarda)
            adapter_res = run_adapter(
                sid,
                endpoint_override=endpoint,
                opener=opener,
                max_items=max_items_per_source,
                max_detail_fetches=max_detail_fetches,
            )
            acc_st = adapter_res.get("accessibility_status", "VERIFIED_PUBLIC_SOURCE")
            pos_cap = adapter_res.get("position_import_capability", "LISTING_SHELL_OR_NO_ACTIVE_RECRUITMENT")
            s_state["accessibility_status"] = acc_st
            s_state["position_import_capability"] = pos_cap

            discovered_anns = adapter_res.get("announcements") or []
            discovered_pos = adapter_res.get("positions") or []
            accepted_anns = 0
            accepted_pos = 0

            if acc_st in ("ACCESS_RESTRICTED", "TEMPORARILY_UNAVAILABLE"):
                s_state["stale"] = True
                if acc_st == "ACCESS_RESTRICTED":
                    restricted_sources.append(sid)
                else:
                    failed_sources.append(sid)
                source_reports.append({
                    "source_id": sid,
                    "action": "ADAPTER_FAILED_PRESERVED_PREVIOUS",
                    "status": acc_st,
                    "error": adapter_res.get("error"),
                })
                continue

            # Kanonik tekilleştirme dizini (idempotent çapraz kaynak birleştirme)
            dedup_index: dict[str, str] = state.setdefault("canonical_dedup_index", {})
            for existing_id, existing_ann in merged_anns.items():
                ek = existing_ann.get("canonicalDedupKey") or canonical_recruitment_key(existing_ann)
                dedup_index.setdefault(ek, existing_id)

            allowed_new_pos_ann_ids: set[str] = set()
            remapped_ann_ids: dict[str, str] = {}
            for raw_ann in discovered_anns:
                norm_ann = _normalize_announcement_for_snapshot(raw_ann)
                if norm_ann["id"] in tombstones:
                    quarantined_records.append({"source_id": sid, "reason": "TOMBSTONED_STALE_RECORD", "id": norm_ann["id"]})
                    continue
                if norm_ann["isTestData"]:
                    quarantined_records.append({"source_id": sid, "reason": "TEST_DATA_REJECTED", "id": norm_ann["id"]})
                    continue
                if norm_ann["announcementEvent"] in EXCLUDED_NON_RECRUITMENT_EVENTS or norm_ann["announcementType"] in ("UNRELATED_NEWS", "GENERAL_INFORMATION"):
                    excl_reason = norm_ann["announcementEvent"] if norm_ann["announcementEvent"] in EXCLUDED_NON_RECRUITMENT_EVENTS else norm_ann["announcementType"]
                    quarantined_records.append({
                        "source_id": sid,
                        "reason": f"EXCLUDED_{excl_reason}",
                        "triageDisposition": norm_ann.get("triageDisposition"),
                        "quarantineReason": norm_ann.get("quarantineReason"),
                        "id": norm_ann["id"],
                    })
                    tombstones.add(norm_ann["id"])
                    merged_anns.pop(norm_ann["id"], None)
                    continue
                if not (norm_ann.get("officialAnnouncementUrl") or "").startswith("https://"):
                    quarantined_records.append({"source_id": sid, "reason": "NON_HTTPS_URL", "id": norm_ann["id"]})
                    continue

                canon_key = norm_ann["canonicalDedupKey"]
                existing_id = norm_ann["id"] if norm_ann["id"] in merged_anns else dedup_index.get(canon_key)
                old_ann = merged_anns.get(existing_id) if existing_id else None

                if old_ann:
                    remapped_ann_ids[norm_ann["id"]] = old_ann["id"]
                    merged_refs = list(dict.fromkeys([*(old_ann.get("sourceReferences") or []), *(norm_ann.get("sourceReferences") or [])]))
                    merged_sids = list(dict.fromkeys([*(old_ann.get("sourceIds") or []), *(norm_ann.get("sourceIds") or [])]))
                    effective_start = norm_ann.get("applicationStartDateIso") or old_ann.get("applicationStartDateIso")
                    effective_deadline = norm_ann.get("applicationDeadlineIso") or old_ann.get("applicationDeadlineIso")
                    material_changed = (
                        old_ann.get("title") != norm_ann.get("title")
                        or (
                            norm_ann.get("applicationDeadlineIso") is not None
                            and old_ann.get("applicationDeadlineIso") != norm_ann.get("applicationDeadlineIso")
                        )
                        or bool(old_ann.get("isCancelled")) != bool(norm_ann.get("isCancelled"))
                    )
                    norm_ann["id"] = old_ann["id"]
                    norm_ann["sourceReferences"] = merged_refs
                    norm_ann["sourceIds"] = merged_sids
                    norm_ann["applicationStartDateIso"] = effective_start
                    norm_ann["applicationDeadlineIso"] = effective_deadline
                    if not norm_ann.get("deadlineTimeVerified") and old_ann.get("deadlineTimeVerified") and has_explicit_time(effective_deadline):
                        norm_ann["deadlineTimeVerified"] = True
                    elif norm_ann.get("deadlineTimeVerified") and not has_explicit_time(effective_deadline):
                        norm_ann["deadlineTimeVerified"] = False
                    for _preserve_key in ("candidateInfoUpdateDeadlineIso", "officialDateEvidence", "officialEvidence"):
                        if not norm_ann.get(_preserve_key) and old_ann.get(_preserve_key):
                            norm_ann[_preserve_key] = old_ann[_preserve_key]
                    # Özgün ilk keşif tarihi ve yayın tarihi korunur (keşif zamanı yayın tarihi OLMAZ!)
                    norm_ann["firstDiscoveryDateIso"] = old_ann.get("firstDiscoveryDateIso") or norm_ann.get("firstDiscoveryDateIso") or now_tr_iso
                    norm_ann["originalPublicationDateIso"] = old_ann.get("originalPublicationDateIso") or norm_ann.get("originalPublicationDateIso")
                    norm_ann["publicationDateIso"] = norm_ann["originalPublicationDateIso"]
                    if material_changed:
                        norm_ann["revisionNumber"] = int(old_ann.get("revisionNumber", 1)) + 1
                        norm_ann["lastModificationDateIso"] = now_tr_iso
                        norm_ann["lastVerifiedIso"] = now_tr_iso
                    else:
                        norm_ann["revisionNumber"] = int(old_ann.get("revisionNumber", 1))
                        norm_ann["lastModificationDateIso"] = old_ann.get("lastModificationDateIso")
                        norm_ann["lastVerifiedIso"] = (
                            extract_genuine_verified_timestamp(old_ann)
                            or extract_genuine_verified_timestamp(norm_ann)
                        )
                else:
                    norm_ann["firstDiscoveryDateIso"] = norm_ann.get("firstDiscoveryDateIso") or now_tr_iso
                    norm_ann["lastVerifiedIso"] = norm_ann.get("lastVerifiedIso") or now_tr_iso
                    if norm_ann["announcementType"] in SUBSEQUENT_NOTICE_TYPES and not norm_ann.get("linkedRecruitmentId"):
                        norm_ann["linkedRecruitmentId"] = link_notice_to_original(norm_ann, list(merged_anns.values()))
                    dedup_index[canon_key] = norm_ann["id"]

                merged_anns[norm_ann["id"]] = norm_ann
                if norm_ann["announcementType"] in POSITION_CREATING_TYPES and norm_ann["lifecycleState"] != "CLOSED":
                    allowed_new_pos_ann_ids.add(norm_ann["id"])
                accepted_anns += 1

            for raw_pos in discovered_pos:
                target_ann_id = remapped_ann_ids.get(raw_pos.get("announcementId", ""), raw_pos.get("announcementId", ""))
                parent_ann = merged_anns.get(target_ann_id)
                is_existing_pos = raw_pos.get("id") in merged_pos
                if not is_existing_pos and parent_ann and parent_ann.get("announcementType") not in POSITION_CREATING_TYPES:
                    quarantined_records.append({
                        "source_id": sid,
                        "reason": f"NON_POSITION_CREATING_NOTICE_{parent_ann.get('announcementType')}",
                        "id": raw_pos.get("id"),
                    })
                    continue
                ok_spec, spec_reasons = validate_specialized_record({
                    "id": raw_pos.get("id"),
                    "source_id": sid,
                    "employment_classification": raw_pos.get("contractType") or "",
                    "is_civil_servant": raw_pos.get("isCivilServant"),
                    "is_permanent_public_employment": raw_pos.get("isPermanentPublicEmployment"),
                    "kpss_required": None if not raw_pos.get("requiredKpssScoreTypes") else True,
                    "is_kpss_free": bool(raw_pos.get("kpssFreeOfficiallyVerified")),
                    "kpss_free_officially_verified": bool(raw_pos.get("kpssFreeOfficiallyVerified")),
                })
                if not ok_spec:
                    quarantined_records.append({"source_id": sid, "reason": "; ".join(spec_reasons), "id": raw_pos.get("id")})
                    continue
                old_pos = merged_pos.get(raw_pos["id"])
                pos_copy = copy.deepcopy(raw_pos)
                pos_copy["announcementId"] = target_ann_id
                if old_pos:
                    pos_changed = (
                        old_pos.get("vacancyCount") != pos_copy.get("vacancyCount")
                        or old_pos.get("qualificationCodes") != pos_copy.get("qualificationCodes")
                        or bool(old_pos.get("isCancelled")) != bool(pos_copy.get("isCancelled"))
                        or old_pos.get("positionTitle") != pos_copy.get("positionTitle")
                    )
                    pos_copy["revisionNumber"] = int(old_pos.get("revisionNumber", 1)) + (1 if pos_changed else 0)
                else:
                    pos_copy.setdefault("revisionNumber", 1)
                merged_pos[pos_copy["id"]] = pos_copy
                accepted_pos += 1

            if accepted_anns > 0 or accepted_pos > 0:
                s_state["last_content_verified_iso"] = now_tr_iso
                new_or_updated_sources.append(sid)
            if pos_cap == "LISTING_SHELL_OR_NO_ACTIVE_RECRUITMENT" and sid in {
                "kariyer_kapisi", "ilan_gov_tr", "jandarma", "jsga", "ogm", "pa",
                "msb", "msb_main", "msu", "gsb", "afad", "yerelyonetimler", "ptm_jandarma"}:
                # Zero extracted is not evidence that the official site has zero listings.
                s_state["stale"] = True
                s_state["last_error"] = "LISTING_COVERAGE_NOT_VERIFIED"
            s_state["records_discovered"] = accepted_anns
            s_state["positions_extracted"] = accepted_pos
            source_reports.append({
                "source_id": sid,
                "action": "ADAPTER_EXECUTED",
                "accessibility_status": acc_st,
                "position_import_capability": pos_cap,
                "announcements_accepted": accepted_anns,
                "positions_extracted": accepted_pos,
                "filtered_out": adapter_res.get("filtered_out", {}),
            })

        if stage58_queue is not None:
            from collector.stage58 import process_queue, merge_queue_listings
            # Run independently of source due/304/hash status under the same execution lock.
            queue_report = process_queue(stage58_queue, now_utc, opener=opener)
            stage58_queue.save()
            merge_queue_listings(stage58_queue, merged_anns, tombstones, now_utc)
            state.setdefault("stage58", {})["documentQueue"] = queue_report
            source_reports.append({"source_id": "iskur_kurum_disi", "action": "STAGE58_DOCUMENT_QUEUE", **queue_report})

        candidate_snapshot = copy.deepcopy(previous_snapshot)
        candidate_snapshot["announcements"] = list(merged_anns.values())
        candidate_snapshot["positions"] = list(merged_pos.values())

        reconciliation_summary: dict[str, Any] = {"applied": False}
        reconciled_removed_ids: set[str] = set()
        reconciled_aliases: dict[str, str] = {}
        if apply_reconciliation:
            from reconcile_stage5_4_1 import reconcile_snapshot_data

            use_verified = (
                reconcile_include_verified
                if reconcile_include_verified is not None
                else (len(previous_snapshot.get("announcements", [])) >= 5)
            )
            candidate_snapshot, rec_report = reconcile_snapshot_data(
                candidate_snapshot,
                now_iso=now_tr_iso,
                excluded_tombstones=tombstones,
                include_verified_campaigns=use_verified,
                prior_removed_records=quarantined_records,
            )
            reconciled_removed_ids = {str(r["id"]) for r in rec_report.get("removedInvalidRecords", []) if r.get("id")}
            reconciled_aliases = dict(rec_report.get("campaignIdAliases") or {})
            reconciliation_summary = {
                "applied": True,
                "stage": rec_report.get("stage", "5.4.3"),
                "classificationRulesVersion": rec_report.get("classificationRulesVersion", CLASSIFICATION_RULES_VERSION),
                "includeVerifiedCampaigns": use_verified,
                "removedInvalidCount": rec_report.get("removedInvalidCount", 0),
                "mergedDuplicateCampaignsCount": rec_report.get("mergedDuplicateCampaignsCount", 0),
                "identityConflictCount": rec_report.get("identityConflictCount", 0),
                "eventIdentityStats": rec_report.get("eventIdentityStats", {}),
                "orphanReferencesBefore": rec_report.get("orphanReferencesBefore", 0),
                "orphanReferencesAfter": rec_report.get("orphanReferencesAfter", 0),
                "referentialIntegrityAudit": rec_report.get("referentialIntegrityAudit", {}),
                "reviewRequiredCount": rec_report.get("reviewRequiredCount", 0),
                "activeOpportunityGateFailuresCount": len(rec_report.get("activeOpportunityGateFailures", [])),
                "triageDispositionBreakdown": rec_report.get("triageDispositionBreakdown", {}),
                "positionAudit": rec_report.get("positionAudit", {}),
            }
        else:
            # Uzlaştırma kapalı olsa bile üretim toplayıcısında evrensel referans bütünlüğünü koru
            clean_anns, clean_pos, clean_aliases, int_audit = enforce_referential_integrity(
                candidate_snapshot["announcements"],
                candidate_snapshot["positions"],
                removed_records=quarantined_records,
                alias_map=dict(state.get("campaign_id_aliases") or {}),
                tombstones=tombstones,
            )
            candidate_snapshot["announcements"] = clean_anns
            candidate_snapshot["positions"] = clean_pos
            reconciled_removed_ids = {str(r["id"]) for r in int_audit.get("quarantinedDependentEvents", []) if r.get("id")}
            reconciled_aliases = clean_aliases
            reconciliation_summary = {
                "applied": False,
                "referentialIntegrityApplied": True,
                "orphanReferencesBefore": int_audit["orphanReferencesBefore"],
                "orphanReferencesAfter": int_audit["orphanReferencesAfter"],
                "referentialIntegrityAudit": int_audit,
            }

        if notices:
            candidate_snapshot["officialNotices"] = [notices[k] for k in sorted(notices)]
        valid, quarantine_reasons = validate_snapshot_for_publication(candidate_snapshot, previous_snapshot)
        final_refs = _count_orphan_references(candidate_snapshot["announcements"],
                                              candidate_snapshot["positions"], reconciled_aliases)
        if final_refs["total"]:
            valid = False
            quarantine_reasons.append("REFERENTIAL_INTEGRITY_FAILED")

        sbb_state = state["sources"].get("sbb_kamuilan", {})
        if sbb_state.get("last_checked_utc") == now_utc_iso and isinstance(sbb_state.get("sbbCoverage"), dict):
            sbb_state["sbbCoverage"]["snapshotAccepted"] = valid
            owner = sbb_state["sbbCoverage"].get("ownerCapture")
            if owner:
                owner["snapshotAccepted"] = bool(valid and owner.get("complete"))
                if owner["snapshotAccepted"]:
                    sbb_state["lastAcceptedOwnerCapture"] = {
                        k: owner[k] for k in ("capturedAtUtc", "payloadSha256")}
            if not valid:
                sbb_state["stale"] = True
                sbb_state["last_error"] = "SBB_SNAPSHOT_QUARANTINED"

        if not valid:
            # Karantina: önceki doğrulanmış snapshot ve sürüm ASLA ezilmez; ancak dışlanan gürültü ID'leri tombstone olarak saklanır
            quar_ids = {str(q["id"]) for q in quarantined_records if q.get("id")} | reconciled_removed_ids
            if quar_ids:
                all_excl = tombstones | quar_ids
                state["excluded_invalid_ids"] = sorted(all_excl)
                if isinstance(state.get("campaign_id_aliases"), dict):
                    state["campaign_id_aliases"] = {
                        k: v for k, v in state["campaign_id_aliases"].items()
                        if k != v and v not in all_excl
                    }
                if isinstance(state.get("canonical_dedup_index"), dict):
                    state["canonical_dedup_index"] = {
                        k: v for k, v in state["canonical_dedup_index"].items()
                        if v not in all_excl
                    }
            if quarantined_records:
                state["last_quarantined_records"] = quarantined_records[-100:]
            state["last_run_utc"] = now_utc_iso
            state["last_run_mode"] = "collect"
            state["last_quarantine_reasons"] = quarantine_reasons
            state["sources"].get("osym", {}).pop("official_notices_scanned_v1", None)
            save_monitor_state(state, state_path)
            summary = {
                "mode": "collect",
                "executed_at_utc": now_utc_iso,
                "status": "QUARANTINED_PREVIOUS_PRESERVED",
                "collectorBuild": build,
                "quarantine_reasons": quarantine_reasons,
                "due_sources": due_count,
                "checked_sources": checked_count,
                "fetch_conditional_calls": fetch_calls,
                "reconciliation_summary": reconciliation_summary,
                "data_changed": False,
                "snapshot_version": prev_version,
                "change_events": [],
                "source_reports": source_reports,
            }
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            return summary

        events = detect_snapshot_changes(previous_snapshot, candidate_snapshot, detected_at_utc=now_utc_iso)
        next_content_sha = canonical_content_sha256(candidate_snapshot)
        data_changed = (next_content_sha != prev_content_sha)

        if data_changed:
            next_version = prev_version + 1
            candidate_snapshot["snapshotVersion"] = next_version
            candidate_snapshot["generatedAtIso"] = now_tr_iso
            candidate_snapshot["contentSha256"] = next_content_sha
            candidate_snapshot.setdefault("stats", {})
            candidate_snapshot["stats"]["announcements"] = len(candidate_snapshot["announcements"])
            candidate_snapshot["stats"]["positionsPublished"] = len(candidate_snapshot["positions"])
            _save_snapshot_gz(candidate_snapshot, output_snapshot_gz)
            state["last_good_snapshot_version"] = next_version
            state["last_content_sha256"] = next_content_sha
        else:
            next_version = prev_version
            # İlk kez output_snapshot_gz oluşturuluyorsa baseline içeriğini sürüm/tarih bozmadan kopyala
            if not output_snapshot_gz.exists() and previous_snapshot.get("announcements"):
                _save_snapshot_gz(previous_snapshot, output_snapshot_gz)
            state["last_good_snapshot_version"] = prev_version
            state["last_content_sha256"] = prev_content_sha

        if (pending_sbb_archive is not None
                and pending_sbb_archive[1] <= {a["id"] for a in candidate_snapshot["announcements"]}):
            # Write only after candidate passed validation and snapshot was saved.
            from collector.sbb_owner_capture import write_capture
            try:
                write_capture(sbb_archive_path, pending_sbb_archive[0])
            except OSError:
                sbb_state["sbbCoverage"]["archiveWriteFailed"] = True

        all_quarantined_ids = {str(q["id"]) for q in quarantined_records if q.get("id")} | reconciled_removed_ids
        if all_quarantined_ids:
            state["excluded_invalid_ids"] = sorted(tombstones | all_quarantined_ids)
        if quarantined_records:
            state["last_quarantined_records"] = quarantined_records[-100:]
        if reconciled_aliases or all_quarantined_ids:
            all_excl = tombstones | all_quarantined_ids
            existing_aliases = dict(state.get("campaign_id_aliases") or {})
            existing_aliases.update(reconciled_aliases)
            cleaned_aliases = {
                k: v
                for k, v in existing_aliases.items()
                if k != v and v not in all_excl
            }
            state["campaign_id_aliases"] = dict(sorted(cleaned_aliases.items()))
            if isinstance(state.get("canonical_dedup_index"), dict):
                state["canonical_dedup_index"] = {
                    k: cleaned_aliases.get(v, v)
                    for k, v in state["canonical_dedup_index"].items()
                    if v not in all_excl and cleaned_aliases.get(v, v) not in all_excl
                }

        state["last_run_utc"] = now_utc_iso
        state["last_run_mode"] = "collect"
        state["last_quarantine_reasons"] = []
        save_monitor_state(state, state_path)

        if all_quarantined_ids or reconciled_aliases:
            from reconcile_stage5_4_1 import sanitize_monitor_state

            sanitize_monitor_state(state_path, all_quarantined_ids, alias_map=reconciled_aliases)

        change_summary: dict[str, int] = {}
        for ev in events:
            change_summary[ev.change_type] = change_summary.get(ev.change_type, 0) + 1

        summary = {
            "mode": "collect",
            "executed_at_utc": now_utc_iso,
            "executed_at_istanbul": now_tr_iso,
            "status": "COLLECTED_UPDATED" if data_changed else "COLLECTED_UNCHANGED",
            "collectorBuild": build,
            "officialNoticesCount": len(notices),
            "due_sources": due_count,
            "checked_sources": checked_count,
            "fetch_conditional_calls": fetch_calls,
            "not_modified_sources": not_modified_count,
            "failed_sources": failed_sources,
            "restricted_sources": restricted_sources,
            "updated_sources": new_or_updated_sources,
            "quarantined_records_count": len(quarantined_records),
            "reconciliation_summary": reconciliation_summary,
            "data_changed": data_changed,
            "previous_snapshot_version": prev_version,
            "snapshot_version": next_version,
            "content_sha256": next_content_sha,
            "announcements_total": len(candidate_snapshot["announcements"]),
            "positions_total": len(candidate_snapshot["positions"]),
            "change_event_summary": change_summary,
            "change_events_count": len(events),
            "source_reports": source_reports,
        }
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

        append_structured_log({
            "ts": now_utc_iso,
            "event": "monitor_collect_completed",
            "status": summary["status"],
            "checked_sources": checked_count,
            "fetch_calls": fetch_calls,
            "data_changed": data_changed,
            "snapshot_version": next_version,
            "change_events": len(events),
            "failed_count": len(failed_sources),
            "restricted_count": len(restricted_sources),
        })
        return summary


def run_dry_run(schedule_path: Path = SCHEDULE_PATH, state_path: Path = STATE_PATH, lock_path: Path = LOCK_PATH) -> dict[str, Any]:
    """Açık dry-run doğrulaması: ağ çağrısı yapmaz ve asla canlı toplama başarısı olarak sayılmaz."""
    with ExecutionLock(lock_path):
        schedule = json.loads(schedule_path.read_text(encoding="utf-8"))
        state = load_monitor_state(state_path)
        now_iso = datetime.now(timezone.utc).isoformat()
        state["last_dry_run_utc"] = now_iso
        save_monitor_state(state, state_path)
        append_structured_log({
            "ts": now_iso,
            "event": "monitor_dry_run_only_not_live",
            "configured_sources": len(schedule["sources"]),
            "live_fetch_performed": False,
        })
        return {
            "mode": "dry-run",
            "live_collection_performed": False,
            "configured_sources": len(schedule["sources"]),
            "status": "DRY_RUN_ONLY_NOT_LIVE_SUCCESS",
        }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Liyakat Official Recruitment Monitor & Orchestrator")
    parser.add_argument("--mode", choices=("collect", "dry-run"), default="collect")
    parser.add_argument("--schedule", default=str(SCHEDULE_PATH))
    parser.add_argument("--state-path", default=str(STATE_PATH))
    parser.add_argument("--baseline-snapshot", default=str(BASELINE_SNAPSHOT_GZ))
    parser.add_argument("--output-snapshot", default=str(LATEST_GOOD_SNAPSHOT_GZ))
    parser.add_argument("--summary-path", default=str(LAST_RUN_SUMMARY_PATH))
    parser.add_argument("--sources", default=None, help="Comma-separated source IDs to check (optional).")
    parser.add_argument("--force", action="store_true", help="Ignore target_interval_minutes and check due sources immediately.")
    parser.add_argument("--max-items", type=int, default=40)
    parser.add_argument("--max-detail-fetches", type=int, default=8)
    parser.add_argument("--delay", type=float, default=0.25)
    args = parser.parse_args(argv)

    if args.mode == "dry-run":
        res = run_dry_run(schedule_path=Path(args.schedule), state_path=Path(args.state_path))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    src_filter = {s.strip() for s in args.sources.split(",") if s.strip()} if args.sources else None
    summary = run_collection_cycle(
        schedule_path=Path(args.schedule),
        state_path=Path(args.state_path),
        baseline_snapshot_gz=Path(args.baseline_snapshot),
        output_snapshot_gz=Path(args.output_snapshot),
        summary_path=Path(args.summary_path),
        source_ids_filter=src_filter,
        force=args.force,
        polite_delay_s=args.delay,
        max_items_per_source=args.max_items,
        max_detail_fetches=args.max_detail_fetches,
    )
    print(json.dumps({
        "mode": summary["mode"],
        "status": summary["status"],
        "checked_sources": summary["checked_sources"],
        "fetch_conditional_calls": summary["fetch_conditional_calls"],
        "data_changed": summary["data_changed"],
        "snapshot_version": summary["snapshot_version"],
        "announcements_total": summary.get("announcements_total"),
        "positions_total": summary.get("positions_total"),
        "change_event_summary": summary.get("change_event_summary", {}),
        "failed_sources": summary.get("failed_sources", []),
        "restricted_sources": summary.get("restricted_sources", []),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
