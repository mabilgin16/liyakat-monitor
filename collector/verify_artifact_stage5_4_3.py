#!/usr/bin/env python3
r"""
Aşama 5.4.3: Harici GitHub Run #3 V6 Snapshot Artifact Bağımsız Regresyon ve Sınıflandırma Doğrulayıcısı.

- `verify_artifact_stage5_4_1.py` içindeki tüm güvenlik, manifest, ECDSA P-256,
  bütünlük, tarihsel arşiv (10.980 kayıt) ve Stage 5.4.1/patched kontrollerini yeniden kullanır.
- Üzerine 7 yeni Aşama 5.4.3 evrensel sınıflandırma ve kalite kapısı kontrolü ekler:
  1. `no_internal_transfers_or_employee_notices_active`
  2. `no_legislation_classified_as_deadline_extension`
  3. `follow_up_events_linked_or_queued`
  4. `no_duplicate_examination_announcements`
  5. `active_opportunity_quality_gate_7_checks`
  6. `review_queue_and_quarantine_separated`
  7. `no_inferred_kpss_free_without_official_evidence`
- Orijinal artifact ZIP dosyasını ASLA değiştirmez; öncesi ve sonrası SHA-256 kontrolü yapar.

Windows PowerShell örnek kullanımı:
  py collector/verify_artifact_stage5_4_3.py --artifact .\liyakat-snapshot-dist.zip --report .\stage5_4_3_verification_report.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collector.dedup_and_validation import (
    _EXAM_IDENTITY_EVENTS,
    _tr_norm_text,
    canonical_source_id,
    extract_event_identity,
)
from collector.universal_classifier import (
    CLASSIFICATION_RULES_VERSION,
    EXCLUDED_NON_RECRUITMENT_EVENTS,
    FOLLOW_UP_EVENTS,
    _DHY_BASE_RE,
    classify_record,
    evaluate_active_opportunity_gate,
    tr_lower,
)
from reconcile_stage5_4_1 import reconcile_snapshot_data
from source_coverage_audit_stage5_4_3 import build_source_coverage_audit
from verify_artifact_stage5_4_1 import (
    _extract_safe_artifact,
    _locate_artifact_files,
    _read_snapshot_json,
    sha256_file,
    verify_artifact as _verify_base_541,
)

ISTANBUL_TZ = timezone(timedelta(hours=3))
_LEGISLATION_CUE_RE = re.compile(
    r"(prim\s+ödeme|bildirge\s+verme|borç\s+yapılandırma|7440\s+sayılı|5510\s+sayılı|"
    r"sosyal\s+sigortalar|genel\s+sağlık\s+sigortası|\bgss\b|vergi\s+beyanname|"
    r"sgk\s+(?:genelge|tebliğ)|mevzuat\s+değişikliği|yönetmelik\s+değişikliği)",
    re.I,
)


def _run_stage543_checks(
    reconciled: dict[str, Any],
    rep_first: dict[str, Any],
    effective_now_iso: str,
) -> list[dict[str, Any]]:
    anns = list(reconciled.get("announcements", []))
    pos = list(reconciled.get("positions", []))
    checks: list[dict[str, Any]] = []

    def add(name: str, passed: bool, expected: Any, actual: Any, description: str) -> None:
        checks.append({
            "name": name,
            "passed": bool(passed),
            "expected": expected,
            "actual": actual,
            "description": description,
        })

    # 1. No internal transfers / internal appointments / existing employee notices in active output
    bad_internal: list[dict[str, Any]] = []
    for a in anns:
        ev = str(a.get("announcementEvent") or "")
        cls_check = classify_record(
            title=str(a.get("title") or ""),
            institution=str(a.get("officialInstitution") or ""),
            source_id=str(a.get("sourceId") or ""),
            body_snippet=str(a.get("summary") or ""),
            url=str(a.get("officialAnnouncementUrl") or a.get("officialUrl") or ""),
            now_iso=effective_now_iso,
        )
        if ev in EXCLUDED_NON_RECRUITMENT_EVENTS or cls_check["announcementEvent"] in (
            "INTERNAL_PERSONNEL_TRANSFER",
            "INTERNAL_APPOINTMENT",
            "EXISTING_EMPLOYEE_NOTICE",
        ):
            bad_internal.append({
                "id": a.get("id"),
                "title": a.get("title"),
                "event": ev or cls_check["announcementEvent"],
            })
    add(
        "no_internal_transfers_or_employee_notices_active",
        len(bad_internal) == 0,
        [],
        bad_internal,
        "No internal personnel transfers, internal appointments, or existing employee notices remain in active announcements",
    )

    # 2. No social security / tax / general legislation classified as DEADLINE_EXTENSION
    bad_leg_ext: list[dict[str, Any]] = []
    for a in anns:
        if str(a.get("announcementEvent") or "") == "DEADLINE_EXTENSION":
            combined = tr_lower(f"{a.get('title') or ''} {a.get('summary') or ''}")
            if _LEGISLATION_CUE_RE.search(combined):
                bad_leg_ext.append({"id": a.get("id"), "title": a.get("title")})
    add(
        "no_legislation_classified_as_deadline_extension",
        len(bad_leg_ext) == 0,
        [],
        bad_leg_ext,
        "Unrelated social security, tax, or regulatory changes are never classified as recruitment deadline extensions",
    )

    # 3. Every follow-up event is either linked to a valid parent OR queued in REVIEW_UNLINKED_FOLLOW_UP
    valid_parent_ids = {
        str(a.get("id"))
        for a in anns
        if str(a.get("announcementEvent") or "") == "ORIGINAL_RECRUITMENT"
    }
    bad_follow_ups: list[dict[str, Any]] = []
    for a in anns:
        if str(a.get("announcementEvent") or "") in FOLLOW_UP_EVENTS:
            pid = str(a.get("parentAnnouncementId") or a.get("linkedRecruitmentId") or "").strip()
            td = str(a.get("triageDisposition") or "")
            if pid:
                if pid not in valid_parent_ids:
                    bad_follow_ups.append({"id": a.get("id"), "parentAnnouncementId": pid, "issue": "PARENT_NOT_FOUND"})
            elif td != "REVIEW_UNLINKED_FOLLOW_UP":
                bad_follow_ups.append({"id": a.get("id"), "triageDisposition": td, "issue": "UNLINKED_NOT_QUEUED"})
    add(
        "follow_up_events_linked_or_queued",
        len(bad_follow_ups) == 0,
        [],
        bad_follow_ups,
        "Every follow-up announcement references a verified parent campaign or is explicitly placed in REVIEW_UNLINKED_FOLLOW_UP",
    )

    # 4. Event-identity-aware examination / interview / lottery deduplication check
    #    - FAIL if any verified duplicate remains unmerged (same canonical non-root URL, same doc ref,
    #      or same norm_inst+event_type+title_norm+parent_campaign_id+exam_date).
    #    - PASS (distinctEventsPreserved) if distinguishing official evidence differs (exam_date,
    #      parent_campaign_id, doc_ref, or publication_date when exam_date is not equal).
    #    - For ambiguous same-title different-URL records lacking distinguishing evidence:
    #      FAIL if silently unflagged; if explicitly marked IDENTITY_CONFLICT_REVIEW_REQUIRED
    #      AND queued in reviewQueue["identityConflicts"], report honestly as QUEUED_FOR_REVIEW_NOT_MERGED.
    rq = rep_first.get("reviewQueue") or {}
    queued_conflict_ids = {str(item.get("id")) for item in (rq.get("identityConflicts") or []) if item.get("id")}
    exam_records = [
        (a, extract_event_identity(a))
        for a in anns
        if str(a.get("announcementEvent") or "") in _EXAM_IDENTITY_EVENTS
    ]
    verified_dups: list[dict[str, Any]] = []
    unflagged_conflicts: list[dict[str, Any]] = []
    distinct_events_preserved: list[dict[str, Any]] = []
    identity_conflicts_queued: list[dict[str, Any]] = []

    for i in range(len(exam_records)):
        ann_i, id_i = exam_records[i]
        for j in range(i + 1, len(exam_records)):
            ann_j, id_j = exam_records[j]
            if id_i["norm_inst"] != id_j["norm_inst"] or id_i["event_type"] != id_j["event_type"]:
                continue
            same_url = bool(id_i["norm_url"] and id_j["norm_url"] and id_i["norm_url"] == id_j["norm_url"])
            same_doc = bool(id_i["doc_ref"] and id_j["doc_ref"] and id_i["doc_ref"] == id_j["doc_ref"])
            same_title = bool(id_i["title_norm"] and id_j["title_norm"] and id_i["title_norm"] == id_j["title_norm"])
            diff_doc = bool(id_i["doc_ref"] and id_j["doc_ref"] and id_i["doc_ref"] != id_j["doc_ref"])
            same_parent = bool(
                id_i["parent_campaign_id"]
                and id_j["parent_campaign_id"]
                and id_i["parent_campaign_id"] == id_j["parent_campaign_id"]
            )
            same_exam_date = bool(id_i["exam_date"] and id_j["exam_date"] and id_i["exam_date"] == id_j["exam_date"])

            if (same_url and not diff_doc) or same_doc or (same_title and same_parent and same_exam_date and not diff_doc):
                reason = "SAME_CANONICAL_URL" if (same_url and not diff_doc) else ("SAME_DOC_REF" if same_doc else "SAME_VERIFIED_EVENT")
                verified_dups.append({
                    "keptId": id_i["id"],
                    "duplicateId": id_j["id"],
                    "reason": reason,
                    "title": ann_i.get("title"),
                })
                continue

            if not same_title:
                continue

            diff_reasons: list[str] = []
            if id_i["exam_date"] and id_j["exam_date"] and id_i["exam_date"] != id_j["exam_date"]:
                diff_reasons.append("DIFFERENT_EXAM_DATE")
            if id_i["parent_campaign_id"] and id_j["parent_campaign_id"] and id_i["parent_campaign_id"] != id_j["parent_campaign_id"]:
                diff_reasons.append("DIFFERENT_PARENT_CAMPAIGN")
            if diff_doc:
                diff_reasons.append("DIFFERENT_DOC_REF")
            if (
                id_i["publication_date"]
                and id_j["publication_date"]
                and id_i["publication_date"] != id_j["publication_date"]
                and not same_exam_date
            ):
                diff_reasons.append("DIFFERENT_PUBLICATION_DATE")

            if diff_reasons:
                distinct_events_preserved.append({
                    "firstId": id_i["id"],
                    "secondId": id_j["id"],
                    "distinguishedBy": diff_reasons,
                    "title": ann_i.get("title"),
                })
            else:
                both_flagged = (
                    ann_i.get("eventIdentityStatus") == "IDENTITY_CONFLICT_REVIEW_REQUIRED"
                    and ann_j.get("eventIdentityStatus") == "IDENTITY_CONFLICT_REVIEW_REQUIRED"
                    and id_i["id"] in queued_conflict_ids
                    and id_j["id"] in queued_conflict_ids
                )
                entry = {
                    "firstId": id_i["id"],
                    "secondId": id_j["id"],
                    "firstUrl": id_i["norm_url"],
                    "secondUrl": id_j["norm_url"],
                    "title": ann_i.get("title"),
                    "status": "QUEUED_FOR_REVIEW_NOT_MERGED" if both_flagged else "UNFLAGGED_IDENTITY_CONFLICT",
                }
                if both_flagged:
                    identity_conflicts_queued.append(entry)
                else:
                    unflagged_conflicts.append(entry)

    add(
        "no_duplicate_examination_announcements",
        len(verified_dups) == 0 and len(unflagged_conflicts) == 0,
        {
            "verifiedDuplicates": 0,
            "unflaggedIdentityConflicts": 0,
        },
        {
            "verifiedDuplicates": verified_dups,
            "unflaggedIdentityConflicts": unflagged_conflicts,
            "distinctEventsPreserved": distinct_events_preserved,
            "identityConflictsQueued": identity_conflicts_queued,
            "unresolvedEventIdentityConflictsCount": len(identity_conflicts_queued),
        },
        "No unmerged verified duplicate examination/interview/lottery events remain; distinct verified events are preserved and ambiguous identity conflicts are explicitly queued without silent merging",
    )

    # 5. Active opportunity 7-check quality gate
    gate_failures: list[dict[str, Any]] = []
    open_count = 0
    for a in anns:
        if (
            str(a.get("announcementEvent") or "") == "ORIGINAL_RECRUITMENT"
            and str(a.get("campaignState") or "") == "APPLICATION_OPEN"
            and str(a.get("verificationStatus") or "").upper() != "REVIEW_REQUIRED"
        ):
            open_count += 1
            res = evaluate_active_opportunity_gate(a, now_iso=effective_now_iso)
            if not res["passed"]:
                gate_failures.append({"id": a.get("id"), "failedChecks": res["failedChecks"]})
    add(
        "active_opportunity_quality_gate_7_checks",
        len(gate_failures) == 0,
        {"openEvaluated": open_count, "failures": 0},
        {"openEvaluated": open_count, "failures": gate_failures},
        "Every active APPLICATION_OPEN opportunity passes all 7 Stage 5.4.3 quality gate checks",
    )

    # 6. Review queue and quarantine buckets are cleanly separated (including identityConflicts)
    qb = rep_first.get("quarantineBuckets") or {}
    sep_ok = (
        isinstance(rq.get("potentialGenuineRecruitment"), list)
        and isinstance(rq.get("unlinkedFollowUp"), list)
        and isinstance(rq.get("identityConflicts"), list)
        and isinstance(qb.get("generalInfoPages"), list)
        and isinstance(qb.get("confirmedIrrelevant"), list)
    )
    add(
        "review_queue_and_quarantine_separated",
        sep_ok,
        ["potentialGenuineRecruitment", "unlinkedFollowUp", "identityConflicts", "generalInfoPages", "confirmedIrrelevant"],
        {
            "potentialGenuineRecruitment": len(rq.get("potentialGenuineRecruitment") or []),
            "unlinkedFollowUp": len(rq.get("unlinkedFollowUp") or []),
            "identityConflicts": len(rq.get("identityConflicts") or []),
            "generalInfoPages": len(qb.get("generalInfoPages") or []),
            "confirmedIrrelevant": len(qb.get("confirmedIrrelevant") or []),
        },
        "Review queue and quarantine buckets separate potential recruitments, unlinked follow-ups, event identity conflicts, general info pages, and confirmed irrelevant records",
    )

    # 7. No inferred KPSS_FREE without official evidence
    bad_kpss_free: list[dict[str, Any]] = []
    ann_by_id = {str(a.get("id")): a for a in anns}
    for p in pos:
        if p.get("kpssStatus") == "KPSS_FREE_VERIFIED" or p.get("kpssFreeOfficiallyVerified") is True:
            parent = ann_by_id.get(str(p.get("announcementId") or "")) or {}
            ev_obj = parent.get("officialEvidence") if isinstance(parent.get("officialEvidence"), dict) else {}
            has_proof = (
                ev_obj.get("kpssRuleType") == "KPSS_FREE_VERIFIED"
                or p.get("verificationStatus") == "OFFICIAL_PDF_VERIFIED"
                or any("kpss" in tr_lower(str(s)) for s in (p.get("specialConditions") or []))
            )
            if not has_proof:
                bad_kpss_free.append({"id": p.get("id"), "announcementId": p.get("announcementId")})
    add(
        "no_inferred_kpss_free_without_official_evidence",
        len(bad_kpss_free) == 0,
        [],
        bad_kpss_free,
        "No position is marked KPSS_FREE_VERIFIED without explicit official evidence",
    )

    # 8. No DHY administrative/transfer notices or static Coast Guard reference pages in active/potential recruitment
    leaked_dhy_or_sg: list[dict[str, Any]] = []
    for item in (rq.get("potentialGenuineRecruitment") or []):
        t_raw = str(item.get("title") or "")
        t_low = tr_lower(t_raw)
        u_raw = str(item.get("officialUrl") or "")
        inst_raw = str(item.get("institution") or "")
        cls_check = classify_record(title=t_raw, institution=inst_raw, url=u_raw, now_iso=effective_now_iso)
        if _DHY_BASE_RE.search(t_low) or cls_check["announcementEvent"] in ("GENERAL_INFORMATION", "INTERNAL_PERSONNEL_TRANSFER", "EXISTING_EMPLOYEE_NOTICE"):
            leaked_dhy_or_sg.append({
                "id": item.get("id"),
                "title": t_raw,
                "url": u_raw,
                "detectedEvent": cls_check["announcementEvent"],
            })
    add(
        "no_dhy_or_coast_guard_static_pages_as_potential_recruitment",
        len(leaked_dhy_or_sg) == 0,
        [],
        leaked_dhy_or_sg,
        "No DHY administrative/transfer notifications or static personnel reference pages (e.g. Coast Guard) remain in potentialGenuineRecruitment",
    )

    return checks


def verify_artifact_stage543(
    artifact_path: Path,
    report_path: Path | None = None,
    reconciled_output_path: Path | None = None,
    public_key_pem: str | None = None,
    require_signature: bool = False,
    historical_archive_override: Path | None = None,
    now_iso: str | None = None,
) -> tuple[int, dict[str, Any]]:
    effective_now_iso = now_iso or datetime.now(ISTANBUL_TZ).replace(microsecond=0).isoformat()
    if not artifact_path.exists() or not artifact_path.is_file():
        return 2, {"ok": False, "error": f"Artifact ZIP not found: {artifact_path}"}
    if not zipfile.is_zipfile(artifact_path):
        return 2, {"ok": False, "error": f"File is not a valid ZIP archive: {artifact_path}"}

    sha_before = sha256_file(artifact_path)
    _, base_report = _verify_base_541(
        artifact_path=artifact_path,
        report_path=None,
        reconciled_output_path=reconciled_output_path,
        public_key_pem=public_key_pem,
        require_signature=require_signature,
        historical_archive_override=historical_archive_override,
        now_iso=effective_now_iso,
    )
    if "checks" not in base_report:
        return 2, base_report

    with tempfile.TemporaryDirectory(prefix="liyakat_verify_543_") as td:
        tmp_dir = Path(td)
        _, extracted_files = _extract_safe_artifact(artifact_path, tmp_dir)
        located = _locate_artifact_files(extracted_files)
        raw_snap = _read_snapshot_json(located["snapshot_path"])
        reconciled, rep_first = reconcile_snapshot_data(raw_snap, now_iso=effective_now_iso)

    s543_checks = _run_stage543_checks(reconciled, rep_first, effective_now_iso)
    all_checks = list(base_report["checks"]) + s543_checks
    sha_after = sha256_file(artifact_path)
    all_passed = all(c["passed"] for c in all_checks) and (sha_before == sha_after)

    source_cov = build_source_coverage_audit()
    report = dict(base_report)
    report["stage"] = "5.4.3"
    report["correctionPatch"] = "stage5.4.3-final"
    report["verifier"] = "verify_artifact_stage5_4_3.py"
    report["classificationRulesVersion"] = CLASSIFICATION_RULES_VERSION
    report["overallPassed"] = all_passed
    report["unresolvedEventIdentityConflictsCount"] = len((rep_first.get("reviewQueue") or {}).get("identityConflicts") or [])
    report["artifact"]["sha256Before"] = sha_before
    report["artifact"]["sha256After"] = sha_after
    report["artifact"]["originalArtifactUnmodified"] = (sha_before == sha_after)
    report["classificationAudit"] = {
        "universalCategoryBreakdown": rep_first.get("universalCategoryBreakdown", {}),
        "triageDispositionBreakdown": rep_first.get("triageDispositionBreakdown", {}),
        "followUpLinkStats": rep_first.get("followUpLinkStats", {}),
        "eventIdentityStats": rep_first.get("eventIdentityStats", {}),
        "activeOpportunityGateFailures": rep_first.get("activeOpportunityGateFailures", []),
    }
    report["reviewQueue"] = rep_first.get("reviewQueue", {})
    report["quarantineBuckets"] = rep_first.get("quarantineBuckets", {})
    report["sourceCoverageSummary"] = source_cov.get("scheduleBaselineCounts", {})
    report["checksPassed"] = sum(1 for c in all_checks if c["passed"])
    report["checksTotal"] = len(all_checks)
    report["checks"] = all_checks

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    return (0 if all_passed else 1), report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Stage 5.4.3 standalone regression and universal classification verifier for external snapshot artifact ZIPs."
    )
    parser.add_argument("--artifact", required=True, help="Path to external snapshot artifact ZIP (e.g. liyakat-snapshot-dist.zip).")
    parser.add_argument("--report", default="stage5_4_3_artifact_verification_report.json", help="Output JSON report path.")
    parser.add_argument("--reconciled-output", default=None, help="Optional separate path to write reconciled snapshot .json.gz.")
    parser.add_argument("--public-key-file", default=None, help="Optional ECDSA P-256 public key PEM file.")
    parser.add_argument("--public-key-env", default="LIYAKAT_MANIFEST_PUBLIC_KEY_PEM", help="Env var holding ECDSA P-256 public key PEM.")
    parser.add_argument("--require-signature", action="store_true", help="Fail if manifest.json lacks a verified ECDSA P-256 signature.")
    parser.add_argument("--historical-archive", default=None, help="Optional path to liyakat_historical_v5.json.gzbin if not inside artifact ZIP.")
    parser.add_argument("--now-iso", default=None, help="Optional Europe/Istanbul reference ISO timestamp.")
    args = parser.parse_args(argv)

    pub_pem: str | None = None
    if args.public_key_file:
        pub_pem = Path(args.public_key_file).read_text(encoding="utf-8")
    elif os.environ.get(args.public_key_env):
        pub_pem = os.environ[args.public_key_env]

    rc, report = verify_artifact_stage543(
        artifact_path=Path(args.artifact),
        report_path=Path(args.report) if args.report else None,
        reconciled_output_path=Path(args.reconciled_output) if args.reconciled_output else None,
        public_key_pem=pub_pem,
        require_signature=args.require_signature,
        historical_archive_override=Path(args.historical_archive) if args.historical_archive else None,
        now_iso=args.now_iso,
    )
    print(json.dumps({
        "ok": bool(report.get("overallPassed")),
        "stage": "5.4.3",
        "checksPassed": report.get("checksPassed"),
        "checksTotal": report.get("checksTotal"),
        "reportPath": args.report,
        "originalArtifactUnmodified": report.get("artifact", {}).get("originalArtifactUnmodified"),
        "failedChecks": [c["name"] for c in (report.get("checks") or []) if not c.get("passed")],
    }, ensure_ascii=False, indent=2))
    sys.exit(rc)


if __name__ == "__main__":
    main()
