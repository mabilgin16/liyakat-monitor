#!/usr/bin/env python3
"""Aşama 5.4.3: 31 Resmî İzlenen Kaynak İçin Dürüst Kapsam ve Entegrasyon Denetimi.

Hiçbir erişim kısıtını (WAF, CAPTCHA, auth, TLS sertifika doğrulaması, HTTP yönlendirme)
aşmadan, `monitoring_schedule.json` ve `data/source_audit_stage5_3.json` kayıtlarını
birleştirerek her kaynağın:
- Erişilebilirliğini (`accessibilityStatus`)
- Duyuru keşif durumunu (`announcementDiscoveryStatus`)
- Tam alım metni / tarih çıkarım durumunu (`fullRecruitmentExtractionStatus`)
- Doğrulanmış pozisyon/kadro çıkarım durumunu (`verifiedPositionExtractionStatus`)
- Erişim kısıtı / geçici arıza gerekçesini
ayrı ayrı ve dürüstçe raporlar.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
SCHEDULE_PATH = ROOT / "monitoring_schedule.json"
AUDIT_53_PATH = ROOT / "data" / "source_audit_stage5_3.json"
OUTPUT_PATH = ROOT / "data" / "source_coverage_audit_stage5_4_3.json"


def build_source_coverage_audit(
    schedule_path: Path = SCHEDULE_PATH,
    audit_53_path: Path = AUDIT_53_PATH,
) -> dict[str, Any]:
    schedule = json.loads(schedule_path.read_text(encoding="utf-8"))
    audit_53 = json.loads(audit_53_path.read_text(encoding="utf-8")) if audit_53_path.exists() else {}
    by_sid_53 = {str(x.get("source_id")): x for x in (audit_53.get("sources") or []) if x.get("source_id")}

    sources_out: list[dict[str, Any]] = []
    counts = {
        "totalConfigured": 0,
        "accessible": 0,
        "restricted": 0,
        "temporarilyUnavailable": 0,
        "announcementDiscoveryWorking": 0,
        "fullRecruitmentExtractionVerified": 0,
        "verifiedPositionExtraction": 0,
        "referenceOrConsolidated": 0,
        "spaShellOrNoActiveListings": 0,
    }

    for sc in schedule.get("sources", []):
        sid = str(sc.get("id"))
        a53 = by_sid_53.get(sid, {})
        counts["totalConfigured"] += 1

        sched_status = str(sc.get("status") or "UNKNOWN")
        sched_acc = str(sc.get("accessibility_status") or "UNKNOWN")
        pos_cap = str(sc.get("position_import_capability") or "UNAVAILABLE")
        disc_count = int(a53.get("announcements_discovered") or 0)
        pos_count = int(a53.get("positions_extracted") or 0)
        ver_pos_count = int(a53.get("requirements_verified_positions") or 0)

        if sched_acc.startswith("HTTP_200"):
            acc_bucket = "ACCESSIBLE"
            counts["accessible"] += 1
        elif sched_status == "ACCESS_RESTRICTED" or sched_acc in (
            "HTTP_403_FORBIDDEN",
            "TLS_CERTIFICATE_FAILED",
            "INSECURE_HTTP_REDIRECT_BLOCKED",
        ):
            acc_bucket = "RESTRICTED"
            counts["restricted"] += 1
        else:
            acc_bucket = "TEMPORARILY_UNAVAILABLE"
            counts["temporarilyUnavailable"] += 1

        if pos_cap == "LIVE_POSITION_EXTRACTION":
            integration_tier = "FULL_VERIFIED_POSITION_EXTRACTION"
            full_rec_status = "VERIFIED"
            ver_pos_status = "VERIFIED"
            disc_status = "ACTIVE"
            counts["announcementDiscoveryWorking"] += 1
            counts["fullRecruitmentExtractionVerified"] += 1
            counts["verifiedPositionExtraction"] += 1
        elif pos_cap == "LISTING_AND_PARTIAL_POSITION_EXTRACTION":
            integration_tier = "LISTING_AND_PARTIAL_EXTRACTION"
            full_rec_status = "PARTIAL_VERIFIED_ON_OFFICIAL_PDF_OR_PAGE"
            ver_pos_status = "PARTIAL"
            disc_status = "ACTIVE"
            counts["announcementDiscoveryWorking"] += 1
        elif pos_cap in ("REFERENCE_ONLY", "CONSOLIDATED_UNDER_OSYM"):
            integration_tier = "REFERENCE_OR_CONSOLIDATED_ALIAS"
            full_rec_status = "REFERENCE_ONLY"
            ver_pos_status = "NOT_APPLICABLE_REFERENCE"
            disc_status = "CONSOLIDATED_OR_REFERENCE"
            counts["referenceOrConsolidated"] += 1
        elif pos_cap == "LISTING_DISCOVERY_ONLY":
            integration_tier = "LISTING_DISCOVERY_ONLY"
            full_rec_status = "NOT_YET_FULLY_AUTOMATED"
            ver_pos_status = "NOT_VERIFIED"
            disc_status = "ACTIVE"
            counts["announcementDiscoveryWorking"] += 1
        elif pos_cap == "LISTING_SHELL_OR_NO_ACTIVE_RECRUITMENT":
            integration_tier = "ACCESSIBLE_SPA_OR_NO_STRUCTURED_LISTINGS"
            full_rec_status = "UNAVAILABLE_SPA_OR_SHELL"
            ver_pos_status = "NOT_VERIFIED"
            disc_status = "LIMITED_SHELL"
            counts["spaShellOrNoActiveListings"] += 1
        else:
            integration_tier = "BLOCKED_OR_UNAVAILABLE_NO_BYPASS"
            full_rec_status = "UNAVAILABLE"
            ver_pos_status = "UNAVAILABLE"
            disc_status = "UNAVAILABLE"

        sources_out.append({
            "sourceId": sid,
            "canonicalSourceId": sc.get("canonical_source_id") or a53.get("canonical_source_id") or sid,
            "name": sc.get("name"),
            "domain": sc.get("domain"),
            "endpoint": sc.get("endpoint"),
            "accessMethod": sc.get("access_method"),
            "accessibilityBucket": acc_bucket,
            "accessibilityDetail": sched_acc,
            "integrationTier": integration_tier,
            "announcementDiscoveryStatus": disc_status,
            "fullRecruitmentExtractionStatus": full_rec_status,
            "verifiedPositionExtractionStatus": ver_pos_status,
            "run1ObservedAnnouncementsDiscovered": disc_count,
            "run1ObservedPositionsExtracted": pos_count,
            "run1ObservedRequirementsVerifiedPositions": ver_pos_count,
            "restrictionOrFailureReason": a53.get("diagnosis") or (None if acc_bucket == "ACCESSIBLE" else sched_acc),
            "bypassAttempted": False,
            "note": sc.get("note"),
        })

    return {
        "auditStage": "5.4.3",
        "sourceScheduleVersion": schedule.get("schedule_version"),
        "baselineAuditFile": "collector/data/source_audit_stage5_3.json",
        "liveNetworkReprobePerformed": False,
        "liveNetworkReprobeNote": "Stage 5.4.3 coverage audit synthesizes monitoring_schedule.json and prior live Run audit data without bypassing auth/CAPTCHA/WAF/TLS restrictions.",
        "ownerReportedRun3Summary": {
            "totalMonitoredSources": 31,
            "accessible": 20,
            "restricted": 5,
            "unavailable": 6,
            "note": "Owner-reported from GitHub Actions Run #3; schedule-level historical audit counts are reported separately below in scheduleBaselineCounts.",
        },
        "scheduleBaselineCounts": counts,
        "sources": sources_out,
    }


def main() -> None:
    audit = build_source_coverage_audit()
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(audit["scheduleBaselineCounts"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
