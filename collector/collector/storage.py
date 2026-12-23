"""Yerel SQLite depolama ve Android uyumlu sürümlü JSON / gzip snapshot dışa aktarımı."""

from __future__ import annotations

import gzip
import json
import sqlite3
from pathlib import Path

from .models import (
    DiscoveredDocument,
    ParsedGraduationProgram,
    ParsedPosition,
    ParsedQualificationCode,
    now_istanbul_iso,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS source_documents (
    url TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    period_code TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    title TEXT NOT NULL,
    resolved_url TEXT,
    local_path TEXT,
    file_size_bytes INTEGER,
    sha256 TEXT,
    etag TEXT,
    last_modified TEXT,
    page_count INTEGER,
    retrieved_at_iso TEXT,
    document_version TEXT,
    status TEXT
);

CREATE TABLE IF NOT EXISTS announcements (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    official_institution TEXT NOT NULL,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    publication_date_iso TEXT,
    application_start_date_iso TEXT,
    application_deadline_iso TEXT,
    lifecycle_state TEXT NOT NULL,
    official_announcement_url TEXT,
    official_application_url TEXT,
    original_document_url TEXT,
    verification_status TEXT NOT NULL,
    last_verified_iso TEXT,
    revision_number INTEGER NOT NULL DEFAULT 1,
    is_cancelled INTEGER NOT NULL DEFAULT 0,
    is_test_data INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS positions (
    id TEXT PRIMARY KEY,
    announcement_id TEXT NOT NULL,
    period_code TEXT NOT NULL,
    education_category TEXT NOT NULL,
    preference_code TEXT NOT NULL,
    kurum_kodu TEXT,
    institution_name TEXT NOT NULL,
    employment_classification TEXT,
    position_title TEXT NOT NULL,
    province TEXT,
    district TEXT,
    organization_class TEXT,
    vacancy_count INTEGER,
    qualification_codes_json TEXT NOT NULL,
    source_document_url TEXT NOT NULL,
    source_page INTEGER,
    original_row_text TEXT,
    document_revision TEXT,
    extraction_status TEXT NOT NULL,
    issues_json TEXT NOT NULL,
    FOREIGN KEY (announcement_id) REFERENCES announcements(id)
);

CREATE TABLE IF NOT EXISTS qualification_codes (
    code TEXT PRIMARY KEY,
    education_category TEXT NOT NULL,
    title_tr TEXT NOT NULL,
    description_tr TEXT NOT NULL,
    referenced_program_codes_json TEXT NOT NULL,
    special_condition_refs_json TEXT NOT NULL,
    period_code TEXT NOT NULL,
    source_document_url TEXT NOT NULL,
    source_page INTEGER,
    document_version TEXT,
    verification_status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS graduation_programs (
    program_code TEXT NOT NULL,
    education_category TEXT NOT NULL,
    program_name TEXT NOT NULL,
    period_code TEXT NOT NULL,
    source_document_url TEXT NOT NULL,
    source_page INTEGER,
    PRIMARY KEY (program_code, education_category)
);

CREATE TABLE IF NOT EXISTS quarantined_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_document_url TEXT NOT NULL,
    preference_code TEXT,
    page INTEGER,
    issues_json TEXT NOT NULL,
    original_row_text TEXT,
    recorded_at_iso TEXT NOT NULL
);
"""


class CollectorDatabase:
    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def upsert_document(self, doc: DiscoveredDocument) -> None:
        self.conn.execute(
            """
            INSERT INTO source_documents (
                url, source_id, period_code, doc_type, title, resolved_url, local_path,
                file_size_bytes, sha256, etag, last_modified, page_count,
                retrieved_at_iso, document_version, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                resolved_url=excluded.resolved_url,
                local_path=excluded.local_path,
                file_size_bytes=excluded.file_size_bytes,
                sha256=excluded.sha256,
                etag=excluded.etag,
                last_modified=excluded.last_modified,
                page_count=excluded.page_count,
                retrieved_at_iso=excluded.retrieved_at_iso,
                document_version=excluded.document_version,
                status=excluded.status
            """,
            (
                doc.original_url, doc.source_id, doc.period_code, doc.doc_type, doc.title,
                doc.resolved_url, doc.local_path, doc.file_size_bytes, doc.sha256,
                doc.etag, doc.last_modified, doc.page_count, doc.retrieved_at_iso,
                doc.document_version, doc.status,
            ),
        )
        self.conn.commit()

    def upsert_announcement(self, ann: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO announcements (
                id, source_id, official_institution, title, category,
                publication_date_iso, application_start_date_iso, application_deadline_iso,
                lifecycle_state, official_announcement_url, official_application_url,
                original_document_url, verification_status, last_verified_iso,
                revision_number, is_cancelled, is_test_data
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title=excluded.title,
                publication_date_iso=excluded.publication_date_iso,
                application_start_date_iso=excluded.application_start_date_iso,
                application_deadline_iso=excluded.application_deadline_iso,
                lifecycle_state=excluded.lifecycle_state,
                verification_status=excluded.verification_status,
                last_verified_iso=excluded.last_verified_iso,
                revision_number=excluded.revision_number,
                is_cancelled=excluded.is_cancelled
            """,
            (
                ann["id"], ann["source_id"], ann["official_institution"], ann["title"], ann["category"],
                ann.get("publication_date_iso"), ann.get("application_start_date_iso"),
                ann.get("application_deadline_iso"), ann.get("lifecycle_state", "DATE_UNKNOWN"),
                ann.get("official_announcement_url"), ann.get("official_application_url"),
                ann.get("original_document_url"), ann.get("verification_status", "VERIFIED"),
                ann.get("last_verified_iso", now_istanbul_iso()), ann.get("revision_number", 1),
                1 if ann.get("is_cancelled") else 0, 1 if ann.get("is_test_data") else 0,
            ),
        )
        self.conn.commit()

    def upsert_positions(self, positions: list[ParsedPosition]) -> None:
        self.conn.executemany(
            """
            INSERT INTO positions (
                id, announcement_id, period_code, education_category, preference_code,
                kurum_kodu, institution_name, employment_classification, position_title,
                province, district, organization_class, vacancy_count, qualification_codes_json,
                source_document_url, source_page, original_row_text, document_revision,
                extraction_status, issues_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                institution_name=excluded.institution_name,
                position_title=excluded.position_title,
                province=excluded.province,
                district=excluded.district,
                vacancy_count=excluded.vacancy_count,
                qualification_codes_json=excluded.qualification_codes_json,
                source_page=excluded.source_page,
                original_row_text=excluded.original_row_text,
                extraction_status=excluded.extraction_status,
                issues_json=excluded.issues_json
            """,
            [
                (
                    p.id, p.announcement_id, p.period_code, p.education_category, p.preference_code,
                    p.kurum_kodu, p.institution_name, p.employment_classification, p.position_title,
                    p.province, p.district, p.organization_class, p.vacancy_count,
                    json.dumps(p.qualification_codes, ensure_ascii=False),
                    p.source_document_url, p.source_page, p.original_row_text,
                    p.document_revision, p.extraction_status,
                    json.dumps(p.issues, ensure_ascii=False),
                )
                for p in positions
            ],
        )
        self.conn.commit()

    def upsert_qualification_codes(self, codes: list[ParsedQualificationCode]) -> None:
        self.conn.executemany(
            """
            INSERT INTO qualification_codes (
                code, education_category, title_tr, description_tr,
                referenced_program_codes_json, special_condition_refs_json,
                period_code, source_document_url, source_page, document_version, verification_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                description_tr=excluded.description_tr,
                referenced_program_codes_json=excluded.referenced_program_codes_json,
                source_page=excluded.source_page,
                verification_status=excluded.verification_status
            """,
            [
                (
                    c.code, c.education_category, c.title_tr, c.description_tr,
                    json.dumps(c.referenced_program_codes, ensure_ascii=False),
                    json.dumps(c.special_condition_refs, ensure_ascii=False),
                    c.period_code, c.source_document_url, c.source_page,
                    c.document_version, c.verification_status,
                )
                for c in codes
            ],
        )
        self.conn.commit()

    def upsert_graduation_programs(self, programs: list[ParsedGraduationProgram]) -> None:
        self.conn.executemany(
            """
            INSERT INTO graduation_programs (
                program_code, education_category, program_name, period_code, source_document_url, source_page
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(program_code, education_category) DO UPDATE SET
                program_name=excluded.program_name,
                source_page=excluded.source_page
            """,
            [
                (p.program_code, p.education_category, p.program_name, p.period_code, p.source_document_url, p.source_page)
                for p in programs
            ],
        )
        self.conn.commit()

    def record_quarantined(self, source_document_url: str, rows: list[dict]) -> None:
        now = now_istanbul_iso()
        self.conn.executemany(
            """
            INSERT INTO quarantined_rows (source_document_url, preference_code, page, issues_json, original_row_text, recorded_at_iso)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    source_document_url,
                    r.get("preference_code"),
                    r.get("page"),
                    json.dumps(r.get("issues", []), ensure_ascii=False),
                    r.get("original_row_text"),
                    now,
                )
                for r in rows
            ],
        )
        self.conn.commit()

    def export_android_snapshot(self, out_json_path: Path, snapshot_version: int = 1) -> dict:
        announcements = [dict(r) for r in self.conn.execute("SELECT * FROM announcements WHERE is_test_data = 0").fetchall()]
        positions_raw = self.conn.execute("SELECT * FROM positions").fetchall()
        positions = []
        for r in positions_raw:
            d = dict(r)
            d["qualificationCodes"] = json.loads(d.pop("qualification_codes_json"))
            d["issues"] = json.loads(d.pop("issues_json"))
            positions.append(d)
        qcodes = [
            {
                "code": r["code"],
                "category": r["education_category"],
                "titleTr": r["title_tr"],
                "descriptionTr": r["description_tr"],
                "referencedProgramCodes": json.loads(r["referenced_program_codes_json"]),
                "specialConditionRefs": json.loads(r["special_condition_refs_json"]),
                "sourceDocumentUrl": r["source_document_url"],
                "sourcePage": r["source_page"],
                "documentVersion": r["document_version"],
                "verificationStatus": r["verification_status"],
            }
            for r in self.conn.execute("SELECT * FROM qualification_codes").fetchall()
        ]
        grad_programs = [
            {
                "programCode": r["program_code"],
                "educationCategory": r["education_category"],
                "programName": r["program_name"],
                "periodCode": r["period_code"],
                "sourceDocumentUrl": r["source_document_url"],
                "sourcePage": r["source_page"],
            }
            for r in self.conn.execute("SELECT * FROM graduation_programs ORDER BY education_category, program_code").fetchall()
        ]
        docs = [dict(r) for r in self.conn.execute("SELECT * FROM source_documents").fetchall()]
        quarantined_count = self.conn.execute("SELECT COUNT(*) FROM quarantined_rows").fetchone()[0]

        payload = {
            "schemaVersion": 1,
            "snapshotVersion": snapshot_version,
            "generatedAtIso": now_istanbul_iso(),
            "timezone": "Europe/Istanbul",
            "announcements": [
                {
                    "id": a["id"],
                    "sourceId": a["source_id"],
                    "officialInstitution": a["official_institution"],
                    "title": a["title"],
                    "category": a["category"],
                    "publicationDateIso": a["publication_date_iso"],
                    "applicationStartDateIso": a["application_start_date_iso"],
                    "applicationDeadlineIso": a["application_deadline_iso"],
                    "lifecycleState": a["lifecycle_state"],
                    "officialAnnouncementUrl": a["official_announcement_url"],
                    "officialApplicationUrl": a["official_application_url"],
                    "originalDocumentUrl": a["original_document_url"],
                    "verificationStatus": a["verification_status"],
                    "revisionNumber": a["revision_number"],
                    "isCancelled": bool(a["is_cancelled"]),
                    "isTestData": bool(a["is_test_data"]),
                }
                for a in announcements
            ],
            "positions": [
                {
                    "id": p["id"],
                    "announcementId": p["announcement_id"],
                    "positionTitle": p["position_title"],
                    "positionCode": p["preference_code"],
                    "province": p["province"],
                    "district": p["district"],
                    "vacancyCount": p["vacancy_count"],
                    "contractType": p["employment_classification"],
                    "educationCategory": p["education_category"],
                    "qualificationCodes": p["qualificationCodes"],
                    "originalRequirementText": p["original_row_text"],
                    "originalDocumentUrl": p["source_document_url"],
                    "documentPageNumber": p["source_page"],
                    "extractionStatus": p["extraction_status"],
                    "issues": p["issues"],
                    "isTestData": False,
                }
                for p in positions
            ],
            "qualificationCodes": qcodes,
            "graduationPrograms": grad_programs,
            "sourceDocuments": docs,
            "stats": {
                "announcements": len(announcements),
                "positionsPublished": len(positions),
                "positionsEligibilityReady": sum(1 for p in positions if p["extraction_status"] == "ELIGIBILITY_READY"),
                "positionsReviewRequired": sum(1 for p in positions if p["extraction_status"] in ("REVIEW_REQUIRED", "ROW_EXTRACTION_VERIFIED")),
                "positionsQuarantined": quarantined_count,
                "qualificationCodes": len(qcodes),
                "graduationPrograms": len(grad_programs),
                "documents": len(docs),
            },
        }
        out_json_path.parent.mkdir(parents=True, exist_ok=True)
        raw_json = json.dumps(payload, ensure_ascii=False, indent=2)
        out_json_path.write_text(raw_json, encoding="utf-8")
        gz_path = out_json_path.with_suffix(out_json_path.suffix + ".gz")
        with gzip.open(gz_path, "wt", encoding="utf-8") as gz:
            gz.write(raw_json)
        return {
            "json_path": str(out_json_path),
            "json_bytes": len(raw_json.encode("utf-8")),
            "gz_path": str(gz_path),
            "gz_bytes": gz_path.stat().st_size,
            "stats": payload["stats"],
        }
