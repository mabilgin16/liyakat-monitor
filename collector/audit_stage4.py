#!/usr/bin/env python3
"""
Stage 4 Active Code Coverage & Genel Bilgiler Verified Rules Audit.
Reads durable archive + snapshot v3 + semantic audit v3.1 and produces:
  collector/data/stage4_active_code_and_missed_audit.json
"""
from __future__ import annotations

import gzip
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from collector.pure_pdf import PurePdfDocument  # noqa: E402

SNAPSHOT_GZ = ROOT / "data" / "liyakat_snapshot_v3.json.gz"
SEMANTIC_AUDIT = ROOT / "data" / "qualification_semantic_audit_v3_1.json"
GENEL_PDF = ROOT / "archive" / "osym_kpss_2026_2" / "genel-bilgiler-60s0z5-16151004.pdf"
OUT_JSON = ROOT / "data" / "stage4_active_code_and_missed_audit.json"


def check_genel_bilgiler_rules() -> dict:
    """Extract verbatim preference limit, update deadline, and official dates from genel-bilgiler PDF."""
    doc = PurePdfDocument(GENEL_PDF)
    pages = doc.extract_pages_text()
    findings: dict = {
        "source_pdf": GENEL_PDF.name,
        "page_count": doc.page_count,
        "preference_limit": None,
        "preference_limit_evidence": None,
        "preference_limit_page": None,
        "info_update_deadline_evidence": None,
        "info_update_deadline_page": None,
        "end_deadline_evidence": None,
        "end_deadline_page": None,
        "start_date_evidence": None,
        "start_date_page": None,
        "raw_tercih_hits": [],
    }
    for idx, txt in enumerate(pages, start=1):
        norm = re.sub(r"\s+", " ", txt)
        # Direct search for max preference count
        for m in re.finditer(r"[^.]{0,100}(?:en fazla|en çok|azami)\s+\d{1,3}\s+(?:tercih|kadro|pozisyon)[^.]{0,120}", norm, re.IGNORECASE):
            findings["raw_tercih_hits"].append({"page": idx, "text": m.group(0).strip()})
            if findings["preference_limit"] is None:
                m_num = re.search(r"(?:en fazla|en çok|azami)\s+(\d{1,3})", m.group(0), re.IGNORECASE)
                if m_num:
                    findings["preference_limit"] = int(m_num.group(1))
                    findings["preference_limit_evidence"] = m.group(0).strip()
                    findings["preference_limit_page"] = idx
        # Also search for "30" near "tercih"
        if findings["preference_limit"] is None:
            for m in re.finditer(r"[^.]{0,80}\b30\b[^.]{0,80}tercih[^.]{0,80}", norm, re.IGNORECASE):
                findings["raw_tercih_hits"].append({"page": idx, "text": m.group(0).strip()})
        # Check 16:00 info update deadline
        m_upd = re.search(r"[^.]{0,120}16[.:]00[^.]{0,140}\.", norm)
        if m_upd and findings["info_update_deadline_evidence"] is None:
            findings["info_update_deadline_evidence"] = m_upd.group(0).strip()
            findings["info_update_deadline_page"] = idx
        # Check 23:59 end deadline
        m_end = re.search(r"[^.]{0,120}23[.:]59[^.]{0,120}", norm)
        if m_end and findings["end_deadline_evidence"] is None:
            findings["end_deadline_evidence"] = m_end.group(0).strip()
            findings["end_deadline_page"] = idx
        # Check 17 Aralık 2026 start date
        m_start = re.search(r"[^.]{0,100}17\s+Aral[ıi]k\s+2026[^.]{0,120}", norm)
        if m_start and findings["start_date_evidence"] is None:
            findings["start_date_evidence"] = m_start.group(0).strip()
            findings["start_date_page"] = idx
    return findings


def explain_unsupported_reason(code: str, sem_types: list[str], desc: str) -> str:
    d_low = desc.lower()
    if any(k in d_low for k in ("seyahat", "arazi", "vardiya", "görevini yapmaya engel", "sağlık", "bedenen", "ruh")):
        return "Sağlık kurulu, seyahat veya saha/vardiya çalışma koşulu adayın beyanıyla kesin olarak doğrulanamaz; manuel resmi inceleme gerekir."
    if any(k in d_low for k in ("avukat", "ruhsat", "baro")):
        return "Mesleki ruhsat/baro kaydı resmi belge kontrolü gerektirir."
    if any(k in d_low for k in ("yds", "yabancı dil", "kpds", "e-yds")):
        return "Yabancı dil puan türü/geçerlilik tarihi ve ÖSYM denklik kontrolü henüz otomatik puan doğrulayıcıya bağlı değildir."
    if any(k in d_low for k in ("ek açıklama", "özel koşul", "bakınız", "bkz", "özel şart")) or "CROSS_REFERENCE" in sem_types:
        return "Kuruma özgü ek koşul veya özel açıklama metni otomatik yapılandırılmış kurala dönüştürülmemiştir; resmi kılavuzda manuel inceleme gerekir."
    if any(k in d_low for k in ("cinsiyet", "boy", "kilo", "yaş", "yaşını")):
        return "Fiziksel/özel kurum koşulu aday profilinde doğrulanmış alan olarak bulunmamaktadır."
    if any(k in d_low for k in ("deneyim", "sgk", "çalışmış", "hizmet süresi")):
        return "Hizmet/mesleki deneyim süresi SGK/resmi belge doğrulaması gerektirir."
    if any(k in d_low for k in ("sertifika", "kurs", "belge", "ehliyet", "sürücü", "src", "bonservis")):
        return "Belge/sertifika kapsamı ve resmi geçerlilik tarihi kılavuz metnine göre manuel kontrol gerektirir."
    return "Resmi nitelik kodu açıklaması deterministik otomatik kural olarak henüz tanımlanmamıştır."


def main() -> None:
    with gzip.open(SNAPSHOT_GZ, "rt", encoding="utf-8") as f:
        snap = json.load(f)
    with open(SEMANTIC_AUDIT, "r", encoding="utf-8") as f:
        sem_audit = json.load(f)

    sem_by_code = {str(item["code"]): item for item in sem_audit.get("codes", [])}
    qcodes = {str(q["code"]): q for q in snap.get("qualificationCodes", [])}
    positions = snap.get("positions", [])

    code_positions: dict[str, list[dict]] = defaultdict(list)
    code_vacancies: dict[str, int] = Counter()
    code_onlisans: dict[str, int] = Counter()
    code_by_edu: dict[str, Counter] = defaultdict(Counter)

    for p in positions:
        vac = int(p.get("vacancyCount") or 0)
        edu = str(p.get("educationCategory") or "UNKNOWN")
        seen_codes = set(str(c).strip() for c in (p.get("qualificationCodes") or []) if str(c).strip())
        for c in seen_codes:
            code_positions[c].append(p)
            code_vacancies[c] += vac
            code_by_edu[c][edu] += 1
            if edu == "ONLISANS":
                code_onlisans[c] += 1

    active_codes = sorted(code_positions.keys())
    coverage_counts = Counter()
    onlisans_coverage_counts = Counter()
    unsupported_entries = []
    unsupported_pos_ids: set[str] = set()
    onlisans_unsupported_pos_ids: set[str] = set()
    resolved_xref_but_manual = []

    for c in active_codes:
        sem = sem_by_code.get(c, {})
        q = qcodes.get(c, {})
        cov = sem.get("rule_coverage_status") or "UNKNOWN"
        coverage_counts[cov] += 1
        if code_onlisans[c] > 0:
            onlisans_coverage_counts[cov] += 1

        if cov == "MANUAL_REVIEW_REQUIRED":
            pos_list = code_positions[c]
            for p in pos_list:
                unsupported_pos_ids.add(p["id"])
                if str(p.get("educationCategory") or "") == "ONLISANS":
                    onlisans_unsupported_pos_ids.add(p["id"])
            sem_types = sem.get("semantic_types") or []
            xrefs = q.get("specialConditionRefs") or sem.get("referenced_codes") or []
            desc = (q.get("descriptionTr") or q.get("titleTr") or "").strip()
            entry = {
                "code": c,
                "namespace": q.get("category") or sem.get("namespace") or "UNKNOWN",
                "verbatim_description": desc,
                "source_document_url": q.get("sourceDocumentUrl") or sem.get("source_document_url"),
                "source_page": q.get("sourcePage") or sem.get("source_page"),
                "semantic_types": sem_types,
                "cross_references": xrefs,
                "cross_reference_resolved": all(str(r) in qcodes for r in xrefs) if xrefs else None,
                "executable_mandatory_rule": False,
                "affected_positions": len(pos_list),
                "affected_vacancies": code_vacancies[c],
                "onlisans_positions": code_onlisans[c],
                "education_breakdown": dict(code_by_edu[c]),
                "unsupported_reason": explain_unsupported_reason(c, sem_types, desc),
            }
            unsupported_entries.append(entry)
            if xrefs:
                resolved_xref_but_manual.append(c)

    unsupported_entries.sort(key=lambda x: (-x["affected_positions"], x["code"]))
    unsupported_vacancies = sum(int(p.get("vacancyCount") or 0) for p in positions if p["id"] in unsupported_pos_ids)
    onlisans_unsupported_vac = sum(int(p.get("vacancyCount") or 0) for p in positions if p["id"] in onlisans_unsupported_pos_ids)

    genel_rules = check_genel_bilgiler_rules()

    edu_pos = Counter(str(p.get("educationCategory") or "UNKNOWN") for p in positions)
    edu_vac = Counter()
    for p in positions:
        edu_vac[str(p.get("educationCategory") or "UNKNOWN")] += int(p.get("vacancyCount") or 0)

    result = {
        "audit_version": "stage4-audit-v1",
        "snapshot_positions_total": len(positions),
        "snapshot_vacancies_total": sum(int(p.get("vacancyCount") or 0) for p in positions),
        "positions_by_education_level": dict(edu_pos),
        "vacancies_by_education_level": dict(edu_vac),
        "active_distinct_codes_total": len(active_codes),
        "active_coverage_summary": dict(coverage_counts),
        "onlisans_active_distinct_codes_total": sum(1 for c in active_codes if code_onlisans[c] > 0),
        "onlisans_active_coverage_summary": dict(onlisans_coverage_counts),
        "unsupported_active_codes_count": len(unsupported_entries),
        "unsupported_positions_union": len(unsupported_pos_ids),
        "unsupported_vacancies_union": unsupported_vacancies,
        "onlisans_unsupported_positions_union": len(onlisans_unsupported_pos_ids),
        "onlisans_unsupported_vacancies_union": onlisans_unsupported_vac,
        "resolved_cross_ref_but_non_executable_codes": sorted(resolved_xref_but_manual),
        "unsupported_active_codes": unsupported_entries,
        "genel_bilgiler_verified_rules": genel_rules,
        "notes": [
            "Cross-reference resolution means referenced qualification codes exist in the official catalog, NOT that the underlying institutional/health/travel rule can be automatically evaluated from candidate profile data.",
            "Exact CBS Fixture B 8-bucket counts are emitted authoritatively by LiyakatStage4UnitTest directly from ProductionEligibilityEngine + CareerOpportunityClassifier.",
        ],
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(f"Wrote {OUT_JSON}")
    print(f"Active codes: {len(active_codes)} | Coverage: {dict(coverage_counts)}")
    print(f"ONLISANS active codes: {result['onlisans_active_distinct_codes_total']} | Coverage: {dict(onlisans_coverage_counts)}")
    print(f"Unsupported active codes: {len(unsupported_entries)} | Union: {len(unsupported_pos_ids)} pos / {unsupported_vacancies} vac")
    print(f"ONLISANS unsupported union: {len(onlisans_unsupported_pos_ids)} pos / {onlisans_unsupported_vac} vac")
    print(f"Positions by edu: {dict(edu_pos)} | Vacancies by edu: {dict(edu_vac)}")
    print(f"Genel Bilgiler rules: preference_limit={genel_rules['preference_limit']} (p.{genel_rules['preference_limit_page']})")
    print(f"  pref hits: {genel_rules['raw_tercih_hits']}")
    print(f"  16:00 evidence (p.{genel_rules['info_update_deadline_page']}): {genel_rules['info_update_deadline_evidence']}")
    print(f"  23:59 evidence (p.{genel_rules['end_deadline_page']}): {genel_rules['end_deadline_evidence']}")
    print(f"  17 Aralik evidence (p.{genel_rules['start_date_page']}): {genel_rules['start_date_evidence']}")
    print("Top 10 unsupported active codes:")
    for e in unsupported_entries[:10]:
        print(f"  {e['code']} ({e['namespace']}): {e['affected_positions']} pos / {e['affected_vacancies']} vac (onl={e['onlisans_positions']}) | {e['unsupported_reason'][:70]}")


if __name__ == "__main__":
    main()
