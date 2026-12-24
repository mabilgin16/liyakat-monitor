#!/usr/bin/env python3
"""
Stage 5 Complete Active Qualification Coverage Distribution Audit + 7302/7303/7304 Verbatim Audit.
Compares Stage 4.1 baseline (240 active: 195 executable, 4 partial, 41 manual)
against Stage 5 implemented rules:
  - 7302 (Şoför, Genel Bilgiler p.12 Section 2.18): purely references driving license hierarchy (p.15)
    → upgraded from MANUAL_REVIEW_REQUIRED to EXECUTABLE_VERIFIED (no extra hidden rule)!
  - 7303 (Koruma ve Güvenlik Görevlisi, p.10 Section 2.13): 18+ age check + 5188 card deterministic,
    health/criminal/security-investigation strictly REVIEW_REQUIRED → stays PARTIALLY_EXECUTABLE.
  - 7304 (Koruma ve Güvenlik Görevlisi - Silahlı, p.10-11 Section 2.13): 21+ age check (24.12.2005 cutoff!)
    + armed card deterministic; armed health board report/security investigation strictly REVIEW_REQUIRED
    → stays PARTIALLY_EXECUTABLE.

Outputs:
  collector/data/stage5_active_coverage_audit.json
"""
from __future__ import annotations

import gzip
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from collector.pure_pdf import PurePdfDocument  # noqa: E402

SNAPSHOT_GZ = ROOT / "data" / "liyakat_snapshot_v3.json.gz"
SEMANTIC_AUDIT = ROOT / "data" / "qualification_semantic_audit_v3_1.json"
GENEL_PDF = ROOT / "archive" / "osym_kpss_2026_2" / "genel-bilgiler-60s0z5-16151004.pdf"
OUT_JSON = ROOT / "data" / "stage5_active_coverage_audit.json"


def extract_excerpt(pages: list[str], needle: str, page_hint: int, length: int = 900) -> dict:
    idx = max(0, min(len(pages) - 1, page_hint - 1))
    txt = re.sub(r"\s+", " ", pages[idx])
    pos = txt.find(needle)
    if pos < 0:
        return {"page": page_hint, "excerpt": ""}
    return {"page": page_hint, "excerpt": txt[pos : pos + length].strip()}


def main() -> None:
    snap = json.loads(gzip.open(SNAPSHOT_GZ, "rt", encoding="utf-8").read())
    sem_audit = json.loads(SEMANTIC_AUDIT.read_text(encoding="utf-8"))
    sem_by_code = {str(item["code"]): item for item in sem_audit.get("codes", [])}
    qcodes = {str(q["code"]): q for q in snap.get("qualificationCodes", [])}
    positions = snap.get("positions", [])

    # Stage 5 deterministic rule coverage upgrades (strictly grounded in official PDF evidence)
    STAGE5_UPGRADED_TO_EXECUTABLE = {"7302"}  # Genel Bilgiler 2.18 (p.12) → driving license hierarchy (p.15)

    code_positions: dict[str, list[dict]] = defaultdict(list)
    code_by_edu: dict[str, Counter[str]] = defaultdict(Counter)
    for p in positions:
        edu = str(p.get("educationCategory") or "UNKNOWN")
        for c in set(str(x).strip() for x in (p.get("qualificationCodes") or []) if str(x).strip()):
            code_positions[c].append(p)
            code_by_edu[c][edu] += 1

    active_codes = sorted(code_positions.keys())
    cov_status_by_code: dict[str, str] = {}
    baseline_counts = Counter()
    stage5_counts = Counter()
    edu_dist: dict[str, Counter[str]] = {
        "ORTAOGRETIM": Counter(),
        "ONLISANS": Counter(),
        "LISANS": Counter(),
    }

    unsupported_pos_ids: set[str] = set()
    baseline_unsupported_pos_ids: set[str] = set()
    remaining_unsupported: list[str] = []

    for c in active_codes:
        base_cov = sem_by_code.get(c, {}).get("rule_coverage_status") or "MANUAL_REVIEW_REQUIRED"
        baseline_counts[base_cov] += 1
        new_cov = "EXECUTABLE_VERIFIED" if c in STAGE5_UPGRADED_TO_EXECUTABLE else base_cov
        cov_status_by_code[c] = new_cov
        stage5_counts[new_cov] += 1

        for edu in ("ORTAOGRETIM", "ONLISANS", "LISANS"):
            if code_by_edu[c][edu] > 0:
                edu_dist[edu][new_cov] += 1

        if base_cov == "MANUAL_REVIEW_REQUIRED":
            for p in code_positions[c]:
                baseline_unsupported_pos_ids.add(p["id"])
        if new_cov == "MANUAL_REVIEW_REQUIRED":
            remaining_unsupported.append(c)
            for p in code_positions[c]:
                unsupported_pos_ids.add(p["id"])

    affected_vac = sum(int(p.get("vacancyCount") or 0) for p in positions if p["id"] in unsupported_pos_ids)
    base_affected_vac = sum(int(p.get("vacancyCount") or 0) for p in positions if p["id"] in baseline_unsupported_pos_ids)

    # Also compute per-education position counts affected by remaining manual-review codes
    edu_affected_pos = Counter()
    edu_affected_vac = Counter()
    for p in positions:
        if p["id"] in unsupported_pos_ids:
            edu = str(p.get("educationCategory") or "UNKNOWN")
            edu_affected_pos[edu] += 1
            edu_affected_vac[edu] += int(p.get("vacancyCount") or 0)

    pages = PurePdfDocument(GENEL_PDF).extract_pages_text()
    ev_7302 = extract_excerpt(pages, "2.18.", 12, 950)
    ev_7303_p10 = extract_excerpt(pages, "2.13.", 10, 1200)
    ev_7304_p11 = extract_excerpt(pages, "7304", 11, 1000)
    ev_7348 = extract_excerpt(pages, "2.4.", 8, 950)

    result = {
        "audit_version": "stage5-active-coverage-v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "baseline_stage4_1": {
            "active_codes_total": len(active_codes),
            "executable_verified": baseline_counts["EXECUTABLE_VERIFIED"],
            "partially_executable": baseline_counts["PARTIALLY_EXECUTABLE"],
            "manual_review_required": baseline_counts["MANUAL_REVIEW_REQUIRED"],
            "affected_positions": len(baseline_unsupported_pos_ids),
            "affected_vacancies": base_affected_vac,
        },
        "stage5_updated_distribution": {
            "active_codes_total": len(active_codes),
            "executable_verified": stage5_counts["EXECUTABLE_VERIFIED"],
            "partially_executable": stage5_counts["PARTIALLY_EXECUTABLE"],
            "manual_review_required": stage5_counts["MANUAL_REVIEW_REQUIRED"],
            "upgraded_in_stage5": sorted(STAGE5_UPGRADED_TO_EXECUTABLE),
            "remaining_unsupported_codes": remaining_unsupported,
            "affected_positions": len(unsupported_pos_ids),
            "affected_vacancies": affected_vac,
            "positions_cleared_from_manual_review": len(baseline_unsupported_pos_ids) - len(unsupported_pos_ids),
            "vacancies_cleared_from_manual_review": base_affected_vac - affected_vac,
        },
        "coverage_by_education_level": {
            edu: {
                "executable_verified": edu_dist[edu]["EXECUTABLE_VERIFIED"],
                "partially_executable": edu_dist[edu]["PARTIALLY_EXECUTABLE"],
                "manual_review_required": edu_dist[edu]["MANUAL_REVIEW_REQUIRED"],
                "affected_positions": edu_affected_pos[edu],
                "affected_vacancies": edu_affected_vac[edu],
            }
            for edu in ("ORTAOGRETIM", "ONLISANS", "LISANS")
        },
        "code_7302_audit": {
            "status": "EXECUTABLE_VERIFIED",
            "section": "Genel Bilgiler 2.18 (PDF p.12)",
            "affected_positions": len(code_positions["7302"]),
            "mandatory_conditions": ["İlgili sürücü belgesi veya p.15 denklik tablosundaki üst sınıf sürücü belgesi"],
            "hidden_health_or_age_conditions": False,
            "rationale_tr": "Resmî Genel Bilgiler 2.18 maddesi yalnızca Karayolları Trafik Yönetmeliği 75. madde kapsamındaki ehliyet denklik kuralına atıf yapar; ayrı gizli sağlık/yaş şartı içermez.",
            "evidence": ev_7302,
        },
        "code_7303_audit": {
            "status": "PARTIALLY_EXECUTABLE",
            "section": "Genel Bilgiler 2.13 (PDF p.10-11)",
            "affected_positions": len(code_positions["7303"]),
            "deterministic_conditions": ["18 yaşını doldurmuş olmak", "5188 sayılı Kanun kapsamında geçerli Özel Güvenlik Kimlik Kartı (6551)"],
            "manual_review_conditions": ["5237 TCK md.53 / adli sicil ve kovuşturma şartı", "Görevin yapılmasına engel vücut/akıl hastalığı bulunmamak (sağlık kurulu)", "Valilik güvenlik soruşturması ve arşiv araştırması"],
            "medical_records_collected": False,
            "evidence": ev_7303_p10,
        },
        "code_7304_audit": {
            "status": "PARTIALLY_EXECUTABLE",
            "section": "Genel Bilgiler 2.13 (PDF p.10-11)",
            "affected_positions": len(code_positions["7304"]),
            "deterministic_conditions": ["21 yaşını doldurmuş olmak (24 Aralık 2005 ve öncesi doğum)", "5188 sayılı Kanun kapsamında Silahlı Özel Güvenlik Kimlik Kartı"],
            "manual_review_conditions": ["'Silahlı özel güvenlik görevlisi olur' ibareli sağlık kurulu raporu", "5237 TCK md.53 / adli sicil şartı", "Valilik güvenlik soruşturması ve arşiv araştırması"],
            "medical_records_collected": False,
            "evidence": ev_7304_p11,
        },
        "code_7348_regression": {
            "status": "PARTIALLY_EXECUTABLE_DUTY_INFO",
            "section": "Genel Bilgiler 2.4 (PDF p.8)",
            "affected_positions": len(code_positions["7348"]),
            "is_standalone_blocking_requirement": False,
            "evidence": ev_7348,
        },
    }
    OUT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {OUT_JSON}")
    print(f"Stage 4.1 baseline: {result['baseline_stage4_1']}")
    print(f"Stage 5 updated:    exec={stage5_counts['EXECUTABLE_VERIFIED']} partial={stage5_counts['PARTIALLY_EXECUTABLE']} manual={stage5_counts['MANUAL_REVIEW_REQUIRED']} aff_pos={len(unsupported_pos_ids)} aff_vac={affected_vac}")
    print(f"By edu:             {result['coverage_by_education_level']}")


if __name__ == "__main__":
    main()
