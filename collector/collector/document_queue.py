#!/usr/bin/env python3
"""
Stage 5.7.2 — Persistent incremental document processing queue & extended source health summary.

Separates lifecycle stages truthfully:
  A. ANNOUNCEMENT_DISCOVERED
  B. DOCUMENT_RETRIEVED
  C. OCR_COMPLETED
  D. REQUIREMENTS_EXTRACTED
  E. REQUIREMENTS_VALIDATED
  F. ELIGIBILITY_GRADE_AVAILABLE

Prioritization order:
  1. Open announcements with approaching deadlines
  2. Newly discovered announcements
  3. Changed official documents (SHA-256 mismatch)
  4. Upcoming announcements
  5. Previously unresolved documents
  6. Historical announcements
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any


STAGE_PRIORITY = {
    "OPEN_APPROACHING_DEADLINE": 1,
    "NEWLY_DISCOVERED": 2,
    "AMENDED_DOCUMENT": 3,
    "UPCOMING": 4,
    "PREVIOUSLY_UNRESOLVED": 5,
    "HISTORICAL": 6,
}


class PersistentDocumentQueue:
    def __init__(self, state_path: str) -> None:
        self.state_path = state_path
        self.items: dict[str, dict[str, Any]] = {}
        self.province_schedule: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
                    raise ValueError("INVALID_QUEUE_SCHEMA")
                self.items = data["items"]
                self.province_schedule = data.get("province_schedule", {})
                if not isinstance(self.province_schedule, dict):
                    raise ValueError("INVALID_PROVINCE_SCHEDULE")
            except (OSError, ValueError) as exc:
                raise RuntimeError("Document queue unreadable; refusing to overwrite") from exc

    def save(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.state_path)), exist_ok=True)
        tmp = f"{self.state_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "updated_at_iso": datetime.now(timezone.utc).isoformat(),
                    "item_count": len(self.items),
                    "items": self.items,
                    "province_schedule": self.province_schedule,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)

    def enqueue(
        self,
        doc_key: str,
        source_id: str,
        document_url: str,
        priority_class: str = "NEWLY_DISCOVERED",
        document_sha256: str | None = None,
        deadline_iso: str | None = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        existing = self.items.get(doc_key)
        if existing:
            if document_sha256 and existing.get("document_sha256") and existing["document_sha256"] != document_sha256:
                existing["document_sha256"] = document_sha256
                existing["page_evidence"] = {}
                existing["next_page"] = 1
                existing["status"] = "PENDING_OCR"
                existing["priority_class"] = "AMENDED_DOCUMENT"
                existing["attempts"] = 0
                existing["updated_at_iso"] = now_iso
            return
        self.items[doc_key] = {
            "doc_key": doc_key,
            "source_id": source_id,
            "document_url": document_url,
            "document_sha256": document_sha256,
            "deadline_iso": deadline_iso,
            "priority_class": priority_class,
            "status": "PENDING_OCR",
            "stage": "DOCUMENT_RETRIEVED" if document_sha256 else "ANNOUNCEMENT_DISCOVERED",
            "attempts": 0,
            "enqueued_at_iso": now_iso,
            "updated_at_iso": now_iso,
            "last_error": None,
        }

    def next_batch(self, max_items: int = 10, max_attempts: int = 3) -> list[dict[str, Any]]:
        pending = [
            it for it in self.items.values()
            if it.get("status") in ("PENDING_OCR", "RETRY_SCHEDULED") and int(it.get("attempts", 0)) < max_attempts
        ]
        pending.sort(
            key=lambda x: (
                STAGE_PRIORITY.get(x.get("priority_class", "NEWLY_DISCOVERED"), 9),
                x.get("deadline_iso") or "9999-12-31",
                x.get("enqueued_at_iso") or "",
            )
        )
        return pending[:max_items]

    def mark_processed(self, doc_key: str, stage: str = "REQUIREMENTS_EXTRACTED", sha256: str | None = None) -> None:
        if doc_key not in self.items:
            return
        it = self.items[doc_key]
        it["status"] = "COMPLETED"
        it["stage"] = stage
        if sha256:
            it["document_sha256"] = sha256
        it["updated_at_iso"] = datetime.now(timezone.utc).isoformat()
        it["last_error"] = None

    def mark_failed(self, doc_key: str, error: str, max_attempts: int = 3) -> None:
        if doc_key not in self.items:
            return
        it = self.items[doc_key]
        it["attempts"] = int(it.get("attempts", 0)) + 1
        it["last_error"] = error[:240]
        it["status"] = "FAILED" if it["attempts"] >= max_attempts else "RETRY_SCHEDULED"
        it["updated_at_iso"] = datetime.now(timezone.utc).isoformat()

    def build_health_summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        stage_counts: dict[str, int] = {}
        oldest_pending_iso: str | None = None
        for it in self.items.values():
            st = it.get("status", "UNKNOWN")
            counts[st] = counts.get(st, 0) + 1
            sg = it.get("stage", "UNKNOWN")
            stage_counts[sg] = stage_counts.get(sg, 0) + 1
            if st in ("PENDING_OCR", "RETRY_SCHEDULED"):
                ts = it.get("enqueued_at_iso")
                if ts and (oldest_pending_iso is None or ts < oldest_pending_iso):
                    oldest_pending_iso = ts
        return {
            "total_tracked_documents": len(self.items),
            "pending_ocr_documents": counts.get("PENDING_OCR", 0) + counts.get("RETRY_SCHEDULED", 0),
            "completed_documents": counts.get("COMPLETED", 0),
            "failed_documents": counts.get("FAILED", 0),
            "oldest_pending_document_iso": oldest_pending_iso,
            "counts_by_stage": stage_counts,
        }
