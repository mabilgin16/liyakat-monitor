#!/usr/bin/env python3
"""
Stage 3.1 Deterministic Qualification Semantic Audit & CBS Re-Audit.

Outputs:
1. collector/data/qualification_semantic_audit_v3_1.json
2. collector/data/cbs_stage3_1_audit.json
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

DB_PATH = Path("collector/data/liyakat_collector.db")
ARCHIVE_MANIFEST_PATH = Path("collector/archive/osym_kpss_2026_2/manifest.json")
OUT_SEMANTIC_PATH = Path("collector/data/qualification_semantic_audit_v3_1.json")
OUT_CBS_PATH = Path("collector/data/cbs_stage3_1_audit.json")

GUIDE_URL = "https://dokuman.osym.gov.tr/web/2026/12/genel-bilgiler-60s0z5-16151004.pdf"
SPECIAL_URL = "https://dokuman.osym.gov.tr/web/2026/12/ozel-kosullar-5mwc6p-16151653.pdf"

DEADLINE_DATE = date(2026, 12, 24)

# Verified verbatim from genel-bilgiler-60s0z5-16151004.pdf Page 8 (printed p.7), Section 2.4
CODE_7348_CONDITIONAL_SUBCLAUSES = [
    {"clause": "a", "trigger_codes": ["6262"], "duty_tr": "Temizlik hizmetleri"},
    {"clause": "b", "trigger_codes": ["6506", "6510", "6514", "6516"], "duty_tr": "Şoförlük hizmetleri"},
    {"clause": "c", "trigger_codes": ["2117", "3222", "6205"], "duty_tr": "Aşçılık hizmetleri"},
    {"clause": "ç", "trigger_codes": ["2055", "2117"], "require_all": True, "duty_tr": "Garsonluk (SGK: + genel temizlik ve bulaşık yıkama)"},
    {"clause": "d", "trigger_codes": ["2009", "3087", "3097", "3101"], "duty_tr": "Bahçıvanlık hizmetleri"},
    {"clause": "e", "trigger_codes": ["2043", "3014", "3015", "3020"], "duty_tr": "Hastabakıcılık hizmetleri"},
    {"clause": "f", "trigger_codes": ["2049"], "duty_tr": "Gassallık hizmetleri"},
    {"clause": "g", "trigger_codes": ["2111", "3233", "6251", "6297"], "duty_tr": "Kalorifercilik hizmetleri"},
]

EXECUTABLE_DIRECT_CODES = {"1101", "1103", "6506", "6510", "6514", "6516", "6551"}
PARTIALLY_EXECUTABLE_CODES = {"6225", "7303", "7304", "7348"}
WORKING_CONDITION_ONLY_CODES = {"7300"}
HEALTH_SUITABILITY_CODES = {"7247", "7248", "7257"}


def classify_qualification_code(
    row: tuple[Any, ...],
    all_codes: set[str],
    used_positions_count: int,
    used_onlisans_count: int,
) -> dict[str, Any]:
    code, edu_cat, title_tr, desc_tr, prog_json, refs_json, period_code, src_url, src_page, doc_ver, ver_status = row
    prog_codes = json.loads(prog_json or "[]")
    special_refs = json.loads(refs_json or "[]")
    desc = (desc_tr or title_tr or "").strip()
    low = desc.lower()

    semantic_types: list[str] = []
    # Cross-reference detection (explicit "Bakınız:" or special_condition_refs pointing to another code)
    external_refs = [r for r in special_refs if r != code]
    if "bakınız" in low or external_refs:
        semantic_types.append("CROSS_REFERENCE")

    # Determine core semantics
    if ver_status != "VERIFIED" or not desc:
        semantic_types.append("UNRESOLVED")
        coverage = "UNRESOLVED"
    elif code == "7348":
        semantic_types = [
            "JOB_DUTY_DESCRIPTION",
            "CONDITIONAL_REQUIREMENT",
            "CROSS_REFERENCE",
            "WORKING_CONDITION",
        ]
        coverage = "PARTIALLY_EXECUTABLE"
    elif code == "7300":
        semantic_types = ["WORKING_CONDITION", "INFORMATIONAL_NOTICE"]
        coverage = "EXECUTABLE_VERIFIED"
    elif code in HEALTH_SUITABILITY_CODES:
        semantic_types = ["WORKING_CONDITION", "MANDATORY_ELIGIBILITY_REQUIREMENT"]
        coverage = "MANUAL_REVIEW_REQUIRED"
    elif code in {"2001", "3001", "4001"}:
        semantic_types = ["MANDATORY_ELIGIBILITY_REQUIREMENT"]
        coverage = "EXECUTABLE_VERIFIED"
    elif edu_cat in {"ORTAOGRETIM", "ONLISANS", "LISANS"}:
        semantic_types = ["MANDATORY_ELIGIBILITY_REQUIREMENT"]
        if prog_codes:
            coverage = "EXECUTABLE_VERIFIED"
        else:
            coverage = "MANUAL_REVIEW_REQUIRED"
    elif code in EXECUTABLE_DIRECT_CODES:
        semantic_types = ["MANDATORY_ELIGIBILITY_REQUIREMENT"]
        coverage = "EXECUTABLE_VERIFIED"
    elif code in {"6225"}:
        # Subject to guide 3.5 / 3.8 exemptions
        semantic_types = ["MANDATORY_ELIGIBILITY_REQUIREMENT", "EXEMPTION"]
        coverage = "PARTIALLY_EXECUTABLE"
    elif code in {"7303", "7304"}:
        semantic_types = [
            "MANDATORY_ELIGIBILITY_REQUIREMENT",
            "CROSS_REFERENCE",
            "WORKING_CONDITION",
            "MIXED_REQUIREMENT",
        ]
        coverage = "PARTIALLY_EXECUTABLE"
    else:
        if any(k in low for k in ["vardiya", "seyahat", "arazi", "tehlikeli", "sağlık", "gece"]):
            semantic_types.append("WORKING_CONDITION")
        if any(k in low for k in ["sahip olmak", "mezun olmak", "almış olmak", "çalışmış olmak", "belgelemek", "en az", "cinsiyeti", "ruhsat"]):
            semantic_types.append("MANDATORY_ELIGIBILITY_REQUIREMENT")
        if any(k in low for k in ["muaf", "şart değildir", "aranmaz"]):
            semantic_types.append("EXEMPTION")
        if any(k in low for k in ["halinde", "durumunda", "şartıyla", "tercih edecek", "istenen pozisyona"]):
            semantic_types.append("CONDITIONAL_REQUIREMENT")
        if any(k in low for k in ["görevlendirilecek", "görev yapacak", "istihdam edilecek", "hizmetlerinde"]):
            semantic_types.append("JOB_DUTY_DESCRIPTION")
        if any(k in low for k in ["duyurulur", "dikkatine", "uygulanmaktadır", "göz önünde bulundur"]):
            semantic_types.append("INFORMATIONAL_NOTICE")
        if not semantic_types:
            semantic_types.append("INFORMATIONAL_NOTICE")
        elif len(semantic_types) >= 2 and "MIXED_REQUIREMENT" not in semantic_types:
            semantic_types.append("MIXED_REQUIREMENT")

        if used_positions_count == 0 and period_code != "KPSS-2026/2":
            coverage = "NOT_APPLICABLE_TO_CURRENT_PERIOD"
        else:
            coverage = "MANUAL_REVIEW_REQUIRED"

    # Detect statute numbers like '6191 Sayılı Kanun' separately so they are not mistaken for qualification codes
    law_citations = sorted(set(re.findall(r"\b(\d{3,4})\s*[Ss]ayılı\s*[Kk]anun\b", desc)))
    desc_without_laws = re.sub(r"\b\d{3,4}\s*[Ss]ayılı\s*[Kk]anun\b", "", desc)
    # Also detect numeric codes mentioned inside description text ("bakınız ...")
    text_refs = re.findall(r"\b(?:[23467]\d{3})\b", desc_without_laws)
    referenced_codes = sorted({r for r in (external_refs + text_refs) if r != code})
    unresolved_refs = [r for r in referenced_codes if r not in all_codes]

    return {
        "code": code,
        "namespace": edu_cat,
        "period_code": period_code,
        "title_tr": title_tr,
        "semantic_types": semantic_types,
        "rule_coverage_status": coverage,
        "program_code_count": len(prog_codes),
        "referenced_codes": referenced_codes,
        "law_citations": law_citations,
        "unresolved_referenced_codes": unresolved_refs,
        "used_in_positions_count": used_positions_count,
        "used_in_onlisans_count": used_onlisans_count,
        "source_document_url": src_url,
        "source_page": src_page,
        "verification_status": ver_status,
        "evidence_note": (
            "Section 2.4 (genel-bilgiler p.8 / printed p.7): Destek Personeli job duties + conditional sub-clauses a-g"
            if code == "7348"
            else ("Working condition notice: shift system applied" if code == "7300" else None)
        ),
    }


def detect_cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    visited: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:
        visited[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            state = visited.get(nxt, 0)
            if state == 1:
                idx = stack.index(nxt)
                cycles.append(stack[idx:] + [nxt])
            elif state == 0 and nxt in graph:
                dfs(nxt)
        stack.pop()
        visited[node] = 2

    for node in sorted(graph.keys()):
        if visited.get(node, 0) == 0:
            dfs(node)
    return cycles


def evaluate_cbs_position(
    pos_row: tuple[Any, ...],
    qmap: dict[str, tuple[Any, ...]],
    fixture_general_known: bool,
) -> dict[str, Any]:
    pref_code, edu_cat, inst, title, prov, dist, vac, qjson, src_page = pos_row
    qcodes = json.loads(qjson)
    edu_codes = [c for c in qcodes if c[0] in ("2", "3", "4")]
    spec_codes = [c for c in qcodes if c[0] not in ("2", "3", "4")]

    # Candidate profile: CBS 9101, ONLISANS, GRADUATED, KPSSP93=63.0 (2026), B license, no security card
    outcomes: list[str] = []
    independent_failures: set[str] = set()
    unknown_reasons: list[str] = []
    review_reasons: list[str] = []
    duties: list[str] = []
    working_conditions: list[str] = []

    # 1. Citizenship & age 18
    if fixture_general_known:
        outcomes.append("ELIGIBLE")  # Turkish citizen
        outcomes.append("ELIGIBLE")  # Age >= 18
    else:
        outcomes.append("PROFILE_INCOMPLETE")
        unknown_reasons.append("CITIZENSHIP_OR_AGE_UNKNOWN")

    # 2. Education level & program
    if edu_cat != "ONLISANS":
        outcomes.append("INELIGIBLE")
        independent_failures.add("EDUCATION_LEVEL")
    else:
        edu_outs: list[str] = []
        for ec in edu_codes:
            if ec == "3001":
                edu_outs.append("ELIGIBLE")
            else:
                qrow = qmap.get(ec)
                progs = json.loads(qrow[4]) if qrow and qrow[4] else []
                if "9101" in progs:
                    edu_outs.append("ELIGIBLE")
                elif not progs:
                    edu_outs.append("REVIEW_REQUIRED")
                else:
                    edu_outs.append("INELIGIBLE")
        if "ELIGIBLE" in edu_outs:
            outcomes.append("ELIGIBLE")
        elif "REVIEW_REQUIRED" in edu_outs:
            outcomes.append("REVIEW_REQUIRED")
            review_reasons.append("EDUCATION_PROGRAM_UNVERIFIED")
        else:
            outcomes.append("INELIGIBLE")
            independent_failures.add("GRADUATION_PROGRAM")

    # 3. KPSS score: 2026 KPSSP93=63.0 (no official minimum score in OSYM central placement)
    if edu_cat == "ONLISANS":
        outcomes.append("ELIGIBLE")
    else:
        outcomes.append("INELIGIBLE")
        independent_failures.add("KPSS_SCORE_TYPE")

    # 4. Special codes
    qset = set(qcodes)
    for sc in spec_codes:
        if sc == "7348":
            duties.append("Genel Destek Personeli hizmetleri (Kılavuz 2.4, s.8)")
            # Conditional sub-clauses
            for sub in CODE_7348_CONDITIONAL_SUBCLAUSES:
                triggers = sub["trigger_codes"]
                hit = all(t in qset for t in triggers) if sub.get("require_all") else any(t in qset for t in triggers)
                if hit:
                    duties.append(f"Alt bent ({sub['clause']}): {sub['duty_tr']}")
            # 7348 itself is NOT a failure or mandatory review blocker
            continue
        elif sc == "7300":
            working_conditions.append("Vardiya sistemi uygulanmaktadır (7300).")
            continue
        elif sc == "6506":
            outcomes.append("ELIGIBLE")  # Has B
        elif sc in {"6510", "6514", "6516"}:
            outcomes.append("INELIGIBLE")
            independent_failures.add(f"DRIVING_LICENSE_{sc}")
        elif sc in {"6551", "7303", "7304"}:
            outcomes.append("INELIGIBLE")
            independent_failures.add("SECURITY_CARD")  # Deduplicated!
        elif sc in {"1101", "1103"}:
            if fixture_general_known:
                outcomes.append("PROFILE_INCOMPLETE")
                unknown_reasons.append(f"GENDER_{sc}")
            else:
                outcomes.append("PROFILE_INCOMPLETE")
                unknown_reasons.append(f"GENDER_{sc}")
        elif sc == "6225":
            outcomes.append("REVIEW_REQUIRED")
            review_reasons.append("CERTIFICATE_6225_CHECK_EXEMPTION")
        else:
            outcomes.append("REVIEW_REQUIRED")
            review_reasons.append(f"UNSUPPORTED_CODE_{sc}")

    # Combine AllOf
    if "INELIGIBLE" in outcomes:
        status = "INELIGIBLE"
    elif "REVIEW_REQUIRED" in outcomes:
        status = "REVIEW_REQUIRED"
    elif "PROFILE_INCOMPLETE" in outcomes:
        status = "PROFILE_INCOMPLETE"
    else:
        status = "ELIGIBLE"

    missed_cat = None
    if status == "INELIGIBLE":
        if len(independent_failures) == 1 and not unknown_reasons and not review_reasons:
            missed_cat = "SINGLE_CONDITION_MISSED"
        elif len(independent_failures) >= 2:
            missed_cat = "MULTIPLE_CONDITIONS_MISSED"
        else:
            missed_cat = "INELIGIBLE_WITH_OTHER_REVIEW_OR_UNKNOWN"
    elif status == "PROFILE_INCOMPLETE":
        missed_cat = "PROFILE_INCOMPLETE"
    elif status == "REVIEW_REQUIRED":
        missed_cat = "REVIEW_REQUIRED"

    return {
        "preference_code": pref_code,
        "education_category": edu_cat,
        "institution_name": inst,
        "position_title": title,
        "province": prov,
        "district": dist,
        "vacancy_count": vac,
        "qualification_codes": qcodes,
        "source_page": src_page,
        "status": status,
        "independent_failures": sorted(independent_failures),
        "independent_failure_count": len(independent_failures),
        "unknown_reasons": sorted(set(unknown_reasons)),
        "review_reasons": sorted(set(review_reasons)),
        "missed_opportunity_category": missed_cat,
        "duties": duties,
        "working_conditions": working_conditions,
    }


def main() -> None:
    t0 = time.perf_counter()
    con = sqlite3.connect(str(DB_PATH))
    cur = con.cursor()

    qrows = cur.execute(
        "SELECT code, education_category, title_tr, description_tr, referenced_program_codes_json, "
        "special_condition_refs_json, period_code, source_document_url, source_page, document_version, "
        "verification_status FROM qualification_codes ORDER BY code"
    ).fetchall()
    pos_rows = cur.execute(
        "SELECT preference_code, education_category, institution_name, position_title, province, "
        "district, vacancy_count, qualification_codes_json, source_page FROM positions ORDER BY preference_code"
    ).fetchall()

    used_all: Counter[str] = Counter()
    used_onl: Counter[str] = Counter()
    for p in pos_rows:
        for c in json.loads(p[7]):
            used_all[c] += 1
            if p[1] == "ONLISANS":
                used_onl[c] += 1

    all_codes = {r[0] for r in qrows}
    qmap = {r[0]: r for r in qrows}

    classified = [
        classify_qualification_code(r, all_codes, used_all[r[0]], used_onl[r[0]])
        for r in qrows
    ]

    ref_graph = {c["code"]: c["referenced_codes"] for c in classified}
    cycles = detect_cycles(ref_graph)
    unresolved_refs_global = [
        {"code": c["code"], "unresolved_refs": c["unresolved_referenced_codes"]}
        for c in classified
        if c["unresolved_referenced_codes"]
    ]

    sem_counts: Counter[str] = Counter()
    cov_counts: Counter[str] = Counter()
    ns_counts: Counter[str] = Counter()
    for c in classified:
        cov_counts[c["rule_coverage_status"]] += 1
        ns_counts[c["namespace"]] += 1
        for st in c["semantic_types"]:
            sem_counts[st] += 1

    manifest = json.loads(ARCHIVE_MANIFEST_PATH.read_text(encoding="utf-8"))

    # Position-level coverage across 1822 positions
    pos_7348 = [p for p in pos_rows if "7348" in json.loads(p[7])]
    pos_7348_onl = [p for p in pos_7348 if p[1] == "ONLISANS"]
    pos_7348_ort = [p for p in pos_7348 if p[1] == "ORTAOGRETIM"]

    semantic_audit = {
        "schema_version": "stage3.1-semantic-audit-v1",
        "generated_at_iso": datetime.now(timezone.utc).isoformat(),
        "period_code": "KPSS-2026/2",
        "archive_verified": all(d.get("status") == "VERIFIED_SHA256_MATCH" for d in manifest.get("documents", [])),
        "archive_document_count": manifest["document_count"],
        "archive_total_bytes": manifest["total_bytes"],
        "total_qualification_codes": len(classified),
        "referenced_distinct_codes_all_positions": len(used_all),
        "referenced_distinct_codes_onlisans": len(used_onl),
        "namespace_counts": dict(sorted(ns_counts.items())),
        "semantic_type_counts_multilabel": dict(sorted(sem_counts.items())),
        "rule_coverage_counts": dict(sorted(cov_counts.items())),
        "circular_reference_cycles": cycles,
        "unresolved_cross_references": unresolved_refs_global,
        "code_7348_audit": {
            "code": "7348",
            "classification": ["JOB_DUTY_DESCRIPTION", "CONDITIONAL_REQUIREMENT", "CROSS_REFERENCE", "WORKING_CONDITION"],
            "source_document_url": GUIDE_URL,
            "source_pdf_page": 8,
            "source_printed_page": 7,
            "section": "2.4. DESTEK PERSONELİ (7348)",
            "total_positions_referencing_7348": len(pos_7348),
            "total_vacancies_referencing_7348": sum(p[6] for p in pos_7348),
            "onlisans_positions": len(pos_7348_onl),
            "onlisans_vacancies": sum(p[6] for p in pos_7348_onl),
            "ortaogretim_positions": len(pos_7348_ort),
            "ortaogretim_vacancies": sum(p[6] for p in pos_7348_ort),
            "conditional_subclauses": CODE_7348_CONDITIONAL_SUBCLAUSES,
        },
        "deadline_verification": {
            "period_code": "KPSS-2026/2",
            "start_date": "2026-12-17",
            "start_time_verified": False,
            "end_date": "2026-12-24",
            "end_time_local": "23:59",
            "end_time_verified": True,
            "timezone": "Europe/Istanbul",
            "info_update_last_day_time_local": "16:00",
            "source_document_url": GUIDE_URL,
            "source_pdf_page": 2,
            "source_printed_page": 1,
            "verbatim_excerpt": "3.1 Adaylar tercihlerini 17-24 Aralık 2026 tarihleri arasında internet yoluyla ÖSYM’ye gönderebileceklerdir. İnternetten tercih gönderme işlemleri 24 Aralık 2026 günü, saat 23.59’da sona erecektir. Bu süre kesinlikle uzatılmayacaktır.",
        },
        "codes": classified,
    }
    OUT_SEMANTIC_PATH.write_text(json.dumps(semantic_audit, ensure_ascii=False, indent=2), encoding="utf-8")

    # CBS Re-audit: Fixture A (unknown personal fields) & Fixture B (general requirements satisfied)
    def run_fixture(general_known: bool) -> dict[str, Any]:
        ts = time.perf_counter()
        results = [evaluate_cbs_position(p, qmap, general_known) for p in pos_rows]
        elapsed_ms = round((time.perf_counter() - ts) * 1000, 2)

        def summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
            by_status: dict[str, dict[str, int]] = defaultdict(lambda: {"positions": 0, "vacancies": 0})
            by_missed: dict[str, dict[str, int]] = defaultdict(lambda: {"positions": 0, "vacancies": 0})
            for r in items:
                by_status[r["status"]]["positions"] += 1
                by_status[r["status"]]["vacancies"] += r["vacancy_count"]
                if r["missed_opportunity_category"]:
                    by_missed[r["missed_opportunity_category"]]["positions"] += 1
                    by_missed[r["missed_opportunity_category"]]["vacancies"] += r["vacancy_count"]
            return {
                "total_positions": len(items),
                "total_vacancies": sum(r["vacancy_count"] for r in items),
                "by_status": dict(sorted(by_status.items())),
                "by_missed_category": dict(sorted(by_missed.items())),
            }

        onl = [r for r in results if r["education_category"] == "ONLISANS"]
        eligible_items = [r for r in results if r["status"] == "ELIGIBLE"]
        pos_3001_items = [r for r in onl if "3001" in r["qualification_codes"]]
        return {
            "elapsed_ms": elapsed_ms,
            "all_1822_positions": summarize(results),
            "onlisans_656_positions": summarize(onl),
            "eligible_positions": eligible_items,
            "onlisans_3001_breakdown": [
                {
                    "preference_code": r["preference_code"],
                    "institution_name": r["institution_name"],
                    "position_title": r["position_title"],
                    "province": r["province"],
                    "vacancy_count": r["vacancy_count"],
                    "qualification_codes": r["qualification_codes"],
                    "status": r["status"],
                    "independent_failures": r["independent_failures"],
                    "unknown_reasons": r["unknown_reasons"],
                    "review_reasons": r["review_reasons"],
                    "missed_opportunity_category": r["missed_opportunity_category"],
                }
                for r in pos_3001_items
            ],
        }

    cbs_audit = {
        "schema_version": "stage3.1-cbs-audit-v1",
        "generated_at_iso": datetime.now(timezone.utc).isoformat(),
        "candidate_profile": {
            "education_level": "ONLISANS",
            "program_code": "9101",
            "program_name": "COĞRAFİ BİLGİ SİSTEMLERİ",
            "graduation_status": "GRADUATED",
            "kpss_score_type": "KPSSP93",
            "kpss_year": 2026,
            "kpss_score": 63.0,
            "driving_licenses": ["B"],
            "private_security_card": "NONE",
            "preferred_provinces_count": 81,
        },
        "fixture_A_unknown_personal_fields": run_fixture(False),
        "fixture_B_synthetic_general_requirements_satisfied": run_fixture(True),
        "runtime_ms": round((time.perf_counter() - t0) * 1000, 2),
    }
    OUT_CBS_PATH.write_text(json.dumps(cbs_audit, ensure_ascii=False, indent=2), encoding="utf-8")

    # Compact console summary
    print("SEMANTIC AUDIT:", json.dumps({
        "total_codes": semantic_audit["total_qualification_codes"],
        "referenced_all": semantic_audit["referenced_distinct_codes_all_positions"],
        "referenced_onl": semantic_audit["referenced_distinct_codes_onlisans"],
        "coverage": semantic_audit["rule_coverage_counts"],
        "semantic_types": semantic_audit["semantic_type_counts_multilabel"],
        "cycles_count": len(cycles),
        "unresolved_cross_refs_count": len(unresolved_refs_global),
        "code_7348_positions": semantic_audit["code_7348_audit"]["total_positions_referencing_7348"],
    }, ensure_ascii=False))
    print("FIXTURE A (1822):", json.dumps(cbs_audit["fixture_A_unknown_personal_fields"]["all_1822_positions"], ensure_ascii=False))
    print("FIXTURE A (656 ONL):", json.dumps(cbs_audit["fixture_A_unknown_personal_fields"]["onlisans_656_positions"], ensure_ascii=False))
    print("FIXTURE B (1822):", json.dumps(cbs_audit["fixture_B_synthetic_general_requirements_satisfied"]["all_1822_positions"], ensure_ascii=False))
    print("FIXTURE B (656 ONL):", json.dumps(cbs_audit["fixture_B_synthetic_general_requirements_satisfied"]["onlisans_656_positions"], ensure_ascii=False))
    print("FIXTURE B ELIGIBLE:", [(e["preference_code"], e["institution_name"], e["vacancy_count"], e["qualification_codes"]) for e in cbs_audit["fixture_B_synthetic_general_requirements_satisfied"]["eligible_positions"]])


if __name__ == "__main__":
    main()
