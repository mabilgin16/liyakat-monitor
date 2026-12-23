"""Veri modelleri, durum enum'ları ve Europe/Istanbul zaman dilimi yardımcıları."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

ISTANBUL_TZ = ZoneInfo("Europe/Istanbul")

SOURCE_STATUSES = (
    "NOT_VERIFIED",
    "VERIFIED_PUBLIC_SOURCE",
    "ADAPTER_IMPLEMENTED",
    "LIVE_IMPORT_VERIFIED",
    "MANUAL_IMPORT_ONLY",
    "ACCESS_RESTRICTED",
    "TEMPORARILY_UNAVAILABLE",
    "PARSER_REVIEW_REQUIRED",
)

ANNOUNCEMENT_LIFECYCLE_STATES = (
    "UPCOMING",
    "ACTIVE",
    "CLOSED",
    "CANCELLED",
    "SUPERSEDED",
    "DATE_UNKNOWN",
    "REVIEW_REQUIRED",
)

DATA_QUALITY_STATES = (
    "VERIFIED",
    "PARTIALLY_VERIFIED",
    "REVIEW_REQUIRED",
    "REJECTED",
)

VERIFICATION_STAGES = (
    "ROW_EXTRACTION_VERIFIED",
    "REQUIREMENTS_VERIFIED",
    "ELIGIBILITY_READY",
    "REVIEW_REQUIRED",
)


def now_istanbul_iso() -> str:
    return datetime.now(ISTANBUL_TZ).isoformat(timespec="seconds")


def compute_lifecycle_state(
    start_date_iso: str | None,
    deadline_iso: str | None,
    is_cancelled: bool = False,
    is_superseded: bool = False,
    reference_dt: datetime | None = None,
) -> str:
    if is_cancelled:
        return "CANCELLED"
    if is_superseded:
        return "SUPERSEDED"
    if not deadline_iso:
        # Eksik bitiş tarihi kesinlikle ACTIVE varsayılmaz
        return "DATE_UNKNOWN"
    now = (reference_dt or datetime.now(ISTANBUL_TZ)).astimezone(ISTANBUL_TZ)
    try:
        end_date = datetime.fromisoformat(deadline_iso)
        if end_date.tzinfo is None:
            end_date = end_date.replace(hour=23, minute=59, second=59, tzinfo=ISTANBUL_TZ)
    except ValueError:
        return "REVIEW_REQUIRED"

    if start_date_iso:
        try:
            start_date = datetime.fromisoformat(start_date_iso)
            if start_date.tzinfo is None:
                start_date = start_date.replace(hour=0, minute=0, second=0, tzinfo=ISTANBUL_TZ)
            if now < start_date:
                return "UPCOMING"
        except ValueError:
            return "REVIEW_REQUIRED"

    return "ACTIVE" if now <= end_date else "CLOSED"


@dataclass
class DiscoveredDocument:
    source_id: str
    period_code: str
    doc_type: str
    title: str
    original_url: str
    resolved_url: str
    local_path: str | None = None
    file_size_bytes: int | None = None
    sha256: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    page_count: int | None = None
    retrieved_at_iso: str | None = None
    document_version: str = "1"
    status: str = "DISCOVERED"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedPosition:
    id: str
    announcement_id: str
    period_code: str
    education_category: str
    preference_code: str
    kurum_kodu: str | None
    institution_name: str
    employment_classification: str | None
    position_title: str
    province: str | None
    district: str | None
    organization_class: str | None
    vacancy_count: int | None
    qualification_codes: list[str]
    source_document_url: str
    source_page: int
    original_row_text: str
    document_revision: str
    extraction_status: str  # ROW_EXTRACTION_VERIFIED, REQUIREMENTS_VERIFIED, ELIGIBILITY_READY, REVIEW_REQUIRED, VERIFIED, PARTIALLY_VERIFIED, REJECTED
    issues: list[str] = field(default_factory=list)
    verification_stage: str = "ROW_EXTRACTION_VERIFIED"
    unresolved_qcodes: list[str] = field(default_factory=list)
    official_min_application_score: float | None = None  # ÖSYM merkezi yerleştirmede uydurulmaz
    historical_base_score: float | None = None  # Ayrı kavram

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedQualificationCode:
    code: str
    education_category: str
    title_tr: str
    description_tr: str
    referenced_program_codes: list[str]
    special_condition_refs: list[str]
    period_code: str
    source_document_url: str
    source_page: int
    document_version: str
    verification_status: str = "VERIFIED"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedGraduationProgram:
    program_code: str
    program_name: str
    education_category: str
    period_code: str
    source_document_url: str
    source_page: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
