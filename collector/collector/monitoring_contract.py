"""
Stage 3.1 Continuous Monitoring Contract (preparation only — NO production hosting deployed).

Defines:
- Source-specific polling intervals (minutes)
- Change, correction, cancellation, deadline-change, and catalog-change detection
- Source health and stale-data state machine (failed source NEVER yields empty active dataset)
- Incremental snapshot manifest & rollback guard
- Notification deduplication keys
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any


class SourceHealthState(str, Enum):
    HEALTHY = "HEALTHY"
    STALE = "STALE"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"


class ChangeEventType(str, Enum):
    NEW_ANNOUNCEMENT = "NEW_ANNOUNCEMENT"
    CORRECTION_REVISION = "CORRECTION_REVISION"
    CANCELLATION = "CANCELLATION"
    DEADLINE_CHANGED = "DEADLINE_CHANGED"
    CATALOG_UPDATED = "CATALOG_UPDATED"
    NO_CHANGE = "NO_CHANGE"


@dataclass(frozen=True)
class SourcePollingPolicy:
    source_id: str
    poll_interval_minutes: int
    stale_after_minutes: int
    priority_tier: str


# Default zero-cost official source polling policies (for future Stage 4 scheduler)
DEFAULT_POLLING_POLICIES: dict[str, SourcePollingPolicy] = {
    "osym": SourcePollingPolicy("osym", poll_interval_minutes=15, stale_after_minutes=60, priority_tier="CRITICAL"),
    "sbb_kamuilan": SourcePollingPolicy("sbb_kamuilan", poll_interval_minutes=30, stale_after_minutes=120, priority_tier="HIGH"),
    "kariyer_kapisi": SourcePollingPolicy("kariyer_kapisi", poll_interval_minutes=30, stale_after_minutes=120, priority_tier="HIGH"),
    "iskur": SourcePollingPolicy("iskur", poll_interval_minutes=30, stale_after_minutes=120, priority_tier="HIGH"),
    "yerel_yonetimler": SourcePollingPolicy("yerel_yonetimler", poll_interval_minutes=60, stale_after_minutes=240, priority_tier="MEDIUM"),
    "resmi_gazete": SourcePollingPolicy("resmi_gazete", poll_interval_minutes=60, stale_after_minutes=240, priority_tier="MEDIUM"),
    "bakanliklar": SourcePollingPolicy("bakanliklar", poll_interval_minutes=60, stale_after_minutes=240, priority_tier="MEDIUM"),
    "universiteler": SourcePollingPolicy("universiteler", poll_interval_minutes=120, stale_after_minutes=480, priority_tier="NORMAL"),
    "belediyeler": SourcePollingPolicy("belediyeler", poll_interval_minutes=180, stale_after_minutes=720, priority_tier="NORMAL"),
    "osym_catalog": SourcePollingPolicy("osym_catalog", poll_interval_minutes=1440, stale_after_minutes=4320, priority_tier="DAILY"),
}


@dataclass(frozen=True)
class SnapshotManifest:
    schema_version: str
    period_code: str
    revision: int
    sha256: str
    record_count: int
    vacancy_count: int
    generated_at_iso: str
    previous_sha256: str | None = None


@dataclass
class SourcePollResult:
    source_id: str
    fetched_at_iso: str
    success: bool
    http_status: int | None = None
    content_sha256: str | None = None
    error_message: str | None = None
    consecutive_failures: int = 0
    last_good_sha256: str | None = None
    last_good_at_iso: str | None = None
    preserved_previous_records: bool = False
    events: list[ChangeEventType] = field(default_factory=list)


def evaluate_source_health(
    policy: SourcePollingPolicy,
    last_success_iso: str | None,
    consecutive_failures: int,
    now: datetime | None = None,
) -> SourceHealthState:
    """Determine source health without ever claiming failed/missing data is empty/healthy."""
    ref_now = now or datetime.now(timezone.utc)
    if consecutive_failures >= 3:
        return SourceHealthState.FAILED
    if last_success_iso is None:
        return SourceHealthState.FAILED if consecutive_failures > 0 else SourceHealthState.STALE
    last_ok = datetime.fromisoformat(last_success_iso.replace("Z", "+00:00"))
    if last_ok.tzinfo is None:
        last_ok = last_ok.replace(tzinfo=timezone.utc)
    age = ref_now - last_ok
    if consecutive_failures > 0:
        return SourceHealthState.DEGRADED
    if age > timedelta(minutes=policy.stale_after_minutes):
        return SourceHealthState.STALE
    return SourceHealthState.HEALTHY


def detect_announcement_changes(
    previous: dict[str, Any] | None,
    incoming: dict[str, Any],
) -> list[ChangeEventType]:
    """Compare previous vs incoming official announcement metadata deterministically."""
    if previous is None:
        return [ChangeEventType.NEW_ANNOUNCEMENT]
    events: list[ChangeEventType] = []
    if bool(incoming.get("is_cancelled")) and not bool(previous.get("is_cancelled")):
        events.append(ChangeEventType.CANCELLATION)
    if incoming.get("application_deadline_iso") != previous.get("application_deadline_iso"):
        events.append(ChangeEventType.DEADLINE_CHANGED)
    if incoming.get("document_sha256") != previous.get("document_sha256") or (
        incoming.get("revision_number", 1) > previous.get("revision_number", 1)
    ):
        events.append(ChangeEventType.CORRECTION_REVISION)
    if incoming.get("catalog_sha256") != previous.get("catalog_sha256"):
        events.append(ChangeEventType.CATALOG_UPDATED)
    return events or [ChangeEventType.NO_CHANGE]


def validate_incremental_snapshot_update(
    current: SnapshotManifest,
    candidate: SnapshotManifest,
    allow_intentional_shrink: bool = False,
) -> tuple[bool, str]:
    """
    Rollback guard: prevent silently overwriting a valid active dataset with an empty
    or suspiciously truncated snapshot due to an upstream parsing/network error.
    """
    if not candidate.sha256 or len(candidate.sha256) != 64:
        return False, "REJECT_INVALID_SHA256"
    if candidate.record_count <= 0 or candidate.vacancy_count <= 0:
        return False, "REJECT_EMPTY_SNAPSHOT_PRESERVE_PREVIOUS"
    if candidate.revision < current.revision:
        return False, "REJECT_REVISION_REGRESSION"
    if not allow_intentional_shrink and current.record_count > 0:
        ratio = candidate.record_count / current.record_count
        if ratio < 0.80:
            return False, f"REJECT_UNEXPECTED_SHRINK_RATIO_{ratio:.2f}"
    return True, "ACCEPT_INCREMENTAL_UPDATE"


def build_notification_dedup_key(
    source_id: str,
    announcement_id: str,
    event_type: ChangeEventType,
    revision: int,
    payload_sha256: str = "",
) -> str:
    """Stable idempotent key to prevent duplicate candidate alerts on repeated polls."""
    raw = f"{source_id}|{announcement_id}|{event_type.value}|r{revision}|{payload_sha256[:16]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
