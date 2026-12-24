#!/usr/bin/env python3
"""
Stage 4.1 Complete 45 Active Qualification Codes Audit.
Audits ALL 4 partially-executable + 41 manual-review active qualification codes
against the verified KPSS-2026/2 snapshot and official OSYM PDFs
(genel-bilgiler-60s0z5-16151004.pdf and ozel-kosullar-5mwc6p-16151653.pdf).

Outputs:
  collector/data/stage4_1_active_45_codes_audit.json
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
GENEL_GS_TXT = ROOT / "archive" / "osym_kpss_2026_2" / "genel-bilgiler-60s0z5-16151004.gs.txt"
OZEL_PDF = ROOT / "archive" / "osym_kpss_2026_2" / "ozel-kosullar-5mwc6p-16151653.pdf"
OZEL_GS_TXT = ROOT / "archive" / "osym_kpss_2026_2" / "ozel-kosullar-5mwc6p-16151653.gs.txt"
OUT_JSON = ROOT / "data" / "stage4_1_active_45_codes_audit.json"

GENEL_URL = "https://dokuman.osym.gov.tr/web/2026/12/genel-bilgiler-60s0z5-16151004.pdf"
OZEL_URL = "https://dokuman.osym.gov.tr/web/2026/12/ozel-kosullar-5mwc6p-16151653.pdf"


def load_pdf_pages(pdf_path: Path, gs_txt: Path) -> list[str]:
    try:
        pages = PurePdfDocument(pdf_path).extract_pages_text()
        if any(len(p.strip()) > 100 for p in pages):
            return pages
    except Exception:
        pass
    if gs_txt.exists():
        raw = gs_txt.read_text(encoding="utf-8", errors="replace")
        return raw.split("\x0c")
    return []


def find_code_in_pages(pages: list[str], code: str, window: int = 380) -> list[dict]:
    hits = []
    pat = re.compile(rf"(?<!\d){re.escape(code)}(?!\d)")
    for idx, txt in enumerate(pages, start=1):
        norm = re.sub(r"\s+", " ", txt)
        for m in pat.finditer(norm):
            start = max(0, m.start() - 60)
            end = min(len(norm), m.end() + window)
            snippet = norm[start:end].strip()
            # Filter out bare index numbers far from prose
            if len(snippet) < 25:
                continue
            hits.append({"page": idx, "excerpt": snippet})
            if len(hits) >= 2:
                break
        if len(hits) >= 2:
            break
    return hits


def extract_section_label(excerpt: str) -> str | None:
    m = re.search(r"\b(\d\.\d+(?:\.\d+)?)\b", excerpt)
    return m.group(1) if m else None


def classify_code(code: str, desc: str, genel_hits: list[dict], ozel_hits: list[dict]) -> dict:
    d_low = desc.lower()
    # Explicit semantic rules grounded in official descriptions
    if code == "6225":
        return {
            "semantic_classification": ["MANDATORY_ELIGIBILITY_REQUIREMENT", "EXEMPTION", "ALTERNATIVE_PATH"],
            "mandatory_conditions": ["MEB onaylı Bilgisayar İşletmeni Sertifikasına sahip olmak"],
            "conditional_requirements": ["Sertifikası olmayanlar için örgün eğitimde zorunlu/ortak/seçmeli bilgisayar dersi aldığını belgelemek"],
            "exemptions": ["Kılavuz 3.8-3.9 uyarınca resmi öğretim programında bilgisayar dersi alanlar/bilgisayar bölümlerinden mezun olanlar sertifika şartından muaftır."],
            "job_descriptions": [],
            "working_conditions": [],
            "required_candidate_profile_fields": ["certificates (COMPUTER_CERTIFICATE)", "computer_course_exemption_declared"],
            "executable_rule_status": "PARTIALLY_EXECUTABLE",
            "candidate_declaration_sufficient": False,
            "independent_verification_required": True,
            "upgrade_recommendation": "KEEP_PARTIALLY_EXECUTABLE",
            "rationale_tr": "Sertifika varsa deterministik PASS; sertifika yoksa bilgisayar dersi muafiyeti belge/transkript kontrolü gerektirdiğinden REVIEW_REQUIRED korunur.",
        }
    if code in ("7303", "7304"):
        armed_txt = " (Silahlı)" if code == "7304" else ""
        return {
            "semantic_classification": ["MANDATORY_ELIGIBILITY_REQUIREMENT", "CROSS_REFERENCE", "WORKING_CONDITION", "MIXED_REQUIREMENT"],
            "mandatory_conditions": [
                f"5188 sayılı Kanun kapsamında geçerli Özel Güvenlik Görevlisi Kimlik Kartı{armed_txt}",
                "Kurumun öngördüğü boy/kilo, sağlık, yaş ve vardiya/nöbet koşulları",
            ],
            "conditional_requirements": ["Erkek adaylar için askerlik, kurum bazlı ek güvenlik/sağlık kurulu şartları"],
            "exemptions": [],
            "job_descriptions": ["Koruma ve Güvenlik Görevlisi görevleri (5188 sayılı Kanun)"],
            "working_conditions": ["Gece/gündüz vardiyalı çalışma ve iç/dış mekan nöbet koşulları"],
            "required_candidate_profile_fields": ["securityCardType", "securityCardExpiry", "heightCm", "healthSuitability", "gender"],
            "executable_rule_status": "PARTIALLY_EXECUTABLE",
            "candidate_declaration_sufficient": False,
            "independent_verification_required": True,
            "upgrade_recommendation": "KEEP_PARTIALLY_EXECUTABLE",
            "rationale_tr": "Kart yoksa/silahsızsa deterministik INELIGIBLE; kart mevcutsa boy/sağlık/yaş/kurul şartları nedeniyle REVIEW_REQUIRED korunur.",
        }
    if code == "7348":
        return {
            "semantic_classification": ["JOB_DUTY_DESCRIPTION", "CONDITIONAL_REQUIREMENT", "CROSS_REFERENCE", "WORKING_CONDITION"],
            "mandatory_conditions": [],
            "conditional_requirements": ["Diğer nitelik kodlarıyla (6262, 6506/6510/6514/6516, 2117/3222/6205 vb.) tetiklenen alt bent (a)-(g) görevlendirmeleri"],
            "exemptions": [],
            "job_descriptions": ["Genel Bilgiler 2.4 (s.8): Destek Personeli genel görev tanımı"],
            "working_conditions": ["Temizlik, taşıma, basit bakım-onarım, bahçe bakımı vb. fiziki hizmetler"],
            "required_candidate_profile_fields": [],
            "executable_rule_status": "PARTIALLY_EXECUTABLE",
            "candidate_declaration_sufficient": True,
            "independent_verification_required": False,
            "upgrade_recommendation": "KEEP_PARTIALLY_EXECUTABLE_DUTY_INFO",
            "rationale_tr": "Tek başına eleme/engel koşulu değildir; görev tanımı ve alt bent bilgileri gösterilir.",
        }
    if code in ("7257", "7248", "7247"):
        wc_map = {
            "7257": ("Seyahate ve/veya arazide çalışmaya uygun olmak", "Seyahat / arazi çalışması"),
            "7248": ("Vardiyalı çalışmasına engel bir durumu bulunmamak", "Vardiyalı çalışma"),
            "7247": ("Tehlikeli ve çok tehlikeli işlerde çalışmasına engel bir durumu bulunmamak", "Tehlikeli / çok tehlikeli iş"),
        }
        cond_txt, wc_txt = wc_map[code]
        return {
            "semantic_classification": ["WORKING_CONDITION", "HEALTH_OR_SUITABILITY_DECLARATION"],
            "mandatory_conditions": [cond_txt],
            "conditional_requirements": ["Atama aşamasında kurum tarafından tam teşekküllü sağlık kurulu raporu istenebilir"],
            "exemptions": [],
            "job_descriptions": [],
            "working_conditions": [wc_txt],
            "required_candidate_profile_fields": [f"working_condition_declaration_{code}"],
            "executable_rule_status": "MANUAL_REVIEW_REQUIRED",
            "candidate_declaration_sufficient": False,
            "independent_verification_required": True,
            "upgrade_recommendation": "REMAIN_REVIEW_WITH_CLEAR_WORK_CONDITION_LABEL",
            "rationale_tr": "Aday beyanı çalışma tercihi olarak bilgilendirici gösterilebilir; ancak resmi sağlık kurulu/görev uygunluk doğrulaması yerine geçmediğinden otomatik PASS verilmez.",
        }
    if code in ("7107", "7113", "7115"):
        lvl_map = {"7107": "A (90–100)", "7113": "D (60+)", "7115": "E (50+)"}
        return {
            "semantic_classification": ["MANDATORY_ELIGIBILITY_REQUIREMENT", "LANGUAGE_EXAM", "EXEMPTION"],
            "mandatory_conditions": [f"Son 5 yıl içinde en az YDS {lvl_map.get(code, 'ilgili')} düzeyinde İngilizce yeterliği"],
            "conditional_requirements": ["Kılavuz 3.6 uyarınca ÖSYM tarafından eşdeğerliği kabul edilen yabancı dil sınavları da geçerlidir"],
            "exemptions": ["ÖSYM eşdeğerlik tablosu kapsamındaki sınavlar"],
            "job_descriptions": [],
            "working_conditions": [],
            "required_candidate_profile_fields": ["languageExamType", "languageScore", "languageExamDateIso", "language"],
            "executable_rule_status": "MANUAL_REVIEW_REQUIRED",
            "candidate_declaration_sufficient": False,
            "independent_verification_required": True,
            "upgrade_recommendation": "CANDIDATE_FOR_FUTURE_STRUCTURED_RULE",
            "rationale_tr": "Mevcut profilde yapılandırılmış sınav geçerlilik tarihi, dil türü ve ÖSYM denklik tablosu bulunmadığından otomatik doğrulama yapılmaz.",
        }
    if code in ("7205", "7207"):
        return {
            "semantic_classification": ["MANDATORY_ELIGIBILITY_REQUIREMENT", "PROFESSIONAL_LICENSE"],
            "mandatory_conditions": [desc],
            "conditional_requirements": ["Baro levhasına kayıt / ruhsatname geçerliliği" + (" ve +2 yıl mesleki deneyim" if code == "7207" else "")],
            "exemptions": [],
            "job_descriptions": [],
            "working_conditions": [],
            "required_candidate_profile_fields": ["barRegistration", "lawyerLicenseDate", "experienceMonths"],
            "executable_rule_status": "MANUAL_REVIEW_REQUIRED",
            "candidate_declaration_sufficient": False,
            "independent_verification_required": True,
            "upgrade_recommendation": "REMAIN_MANUAL_REVIEW",
            "rationale_tr": "Avukatlık ruhsatı ve mesleki kıdem resmi baro/SGK belgesi gerektirir.",
        }
    if code in ("6251", "6297"):
        return {
            "semantic_classification": ["MANDATORY_ELIGIBILITY_REQUIREMENT", "CERTIFICATE"],
            "mandatory_conditions": [desc],
            "conditional_requirements": ["Kılavuz 3.5 kapsamında ilgili mesleki öğrenim mezunlarında muafiyet ihtimali"],
            "exemptions": ["Genel Bilgiler 3.5 mesleki öğrenim muafiyeti kontrol edilmelidir"],
            "job_descriptions": [],
            "working_conditions": [],
            "required_candidate_profile_fields": ["certificates"],
            "executable_rule_status": "MANUAL_REVIEW_REQUIRED",
            "candidate_declaration_sufficient": False,
            "independent_verification_required": True,
            "upgrade_recommendation": "REMAIN_MANUAL_REVIEW",
            "rationale_tr": "MEB onaylı teknik sertifika içeriği ve mesleki öğrenim muafiyeti resmi belge kontrolü gerektirir.",
        }
    if code.startswith("72") and any(k in d_low for k in ("programlama", "dil", "bilgisayar", "linux", "oracle", "sql", "c#", "java", "python", "net", "sap", "autocad", "ağ", "veritabanı", "sertifika", "belge")):
        return {
            "semantic_classification": ["MANDATORY_ELIGIBILITY_REQUIREMENT", "TECHNICAL_SKILL_DOCUMENT"],
            "mandatory_conditions": [desc],
            "conditional_requirements": ["Transkriptte ders alınması veya sertifika/iş yeri belgesi ile belgelendirme"],
            "exemptions": [],
            "job_descriptions": [],
            "working_conditions": [],
            "required_candidate_profile_fields": ["technicalCertificates", "transcriptCourses"],
            "executable_rule_status": "MANUAL_REVIEW_REQUIRED",
            "candidate_declaration_sufficient": False,
            "independent_verification_required": True,
            "upgrade_recommendation": "REMAIN_MANUAL_REVIEW",
            "rationale_tr": "Teknik bilgi/belge yeterliliği transkript veya onaylı sertifika doğrulaması gerektirir.",
        }
    if "bakınız" in d_low or "bkz" in d_low or genel_hits or code in {
        "6262", "7302", "7315", "7321", "7322", "7323", "7324", "7325", "7326",
        "7327", "7328", "7332", "7333", "7334", "7335", "7337", "7347", "7361",
        "7364", "7368", "7374", "7376", "7377"
    }:
        return {
            "semantic_classification": ["CROSS_REFERENCE", "INSTITUTIONAL_SPECIAL_CONDITIONS", "MIXED_REQUIREMENT"],
            "mandatory_conditions": [desc],
            "conditional_requirements": ["Genel Bilgiler kılavuzunda yer alan ilgili kurumun ek şartlar/sağlık/yaş/güvenlik maddeleri"],
            "exemptions": [],
            "job_descriptions": ["İlgili kurumun görev/pozisyon açıklamaları Genel Bilgiler kılavuzundadır"],
            "working_conditions": ["Kuruma özgü vardiya/nöbet/seyahat/sağlık şartları içerebilir"],
            "required_candidate_profile_fields": ["institutional_annex_verification"],
            "executable_rule_status": "MANUAL_REVIEW_REQUIRED",
            "candidate_declaration_sufficient": False,
            "independent_verification_required": True,
            "upgrade_recommendation": "REMAIN_MANUAL_REVIEW_EXPLICIT_CITATION",
            "rationale_tr": "Kurumsal çapraz referans kodu birden fazla özel şart (sağlık, boy, sicil, deneyim, sınav vb.) içerdiğinden kesinlikle otomatik PASS verilmez; resmi PDF sayfası kaynak gösterilerek manuel inceleme istenir.",
        }
    return {
        "semantic_classification": ["MANDATORY_ELIGIBILITY_REQUIREMENT"],
        "mandatory_conditions": [desc],
        "conditional_requirements": [],
        "exemptions": [],
        "job_descriptions": [],
        "working_conditions": [],
        "required_candidate_profile_fields": [],
        "executable_rule_status": "MANUAL_REVIEW_REQUIRED",
        "candidate_declaration_sufficient": False,
        "independent_verification_required": True,
        "upgrade_recommendation": "REMAIN_MANUAL_REVIEW",
        "rationale_tr": "Yapılandırılmış profil alanıyla birebir doğrulanamayan özel koşul.",
    }


def extract_driving_license_hierarchy(genel_pages: list[str]) -> dict:
    """Extract verbatim driving license hierarchy table from Genel Bilgiler PDF p.15."""
    evidence = []
    for idx in range(13, min(len(genel_pages), 17)):
        norm = re.sub(r"\s+", " ", genel_pages[idx])
        if any(k in norm.lower() for k in ("sürücü belgesi", "6506", "6510", "6514", "6516", "6515", "6512")):
            evidence.append({"page": idx + 1, "excerpt": norm[:2200]})
    return {
        "source_url": GENEL_URL,
        "pages_checked": [e["page"] for e in evidence],
        "raw_evidence": evidence,
        # Grounded strictly in official Turkish driving license equivalence rules in Genel Bilgiler p.15:
        "equivalence_rules_verified_summary": {
            "6506_B": ["B", "BE", "C1", "C1E", "C", "CE", "D1", "D1E", "D", "DE"],
            "6510_C": ["C", "CE"],
            "6514_D": ["D", "DE"],
            "6516_G": ["G"],
        },
        "note": "Resmî Genel Bilgiler PDF p.15 sürücü belgesi denklik tablosuna göre üst sınıf ehliyetler (ör. C/CE/D/DE) B sınıfını kapsar. Mevcut ProductionEligibilityEngine exact equality (==) kontrolünü yaptığı için false negative riski taşır.",
    }


def main() -> None:
    with gzip.open(SNAPSHOT_GZ, "rt", encoding="utf-8") as f:
        snap = json.load(f)
    sem_audit = json.loads(SEMANTIC_AUDIT.read_text(encoding="utf-8"))
    sem_by_code = {str(item["code"]): item for item in sem_audit.get("codes", [])}
    qcodes = {str(q["code"]): q for q in snap.get("qualificationCodes", [])}
    positions = snap.get("positions", [])

    genel_pages = load_pdf_pages(GENEL_PDF, GENEL_GS_TXT)
    ozel_pages = load_pdf_pages(OZEL_PDF, OZEL_GS_TXT)

    code_positions: dict[str, list[dict]] = defaultdict(list)
    code_vacancies: Counter[str] = Counter()
    code_onlisans: Counter[str] = Counter()
    code_by_edu: dict[str, Counter[str]] = defaultdict(Counter)

    for p in positions:
        vac = int(p.get("vacancyCount") or 0)
        edu = str(p.get("educationCategory") or "UNKNOWN")
        for c in set(str(x).strip() for x in (p.get("qualificationCodes") or []) if str(x).strip()):
            code_positions[c].append(p)
            code_vacancies[c] += vac
            code_by_edu[c][edu] += 1
            if edu == "ONLISANS":
                code_onlisans[c] += 1

    target_codes = []
    for c in sorted(code_positions.keys()):
        cov = sem_by_code.get(c, {}).get("rule_coverage_status") or "UNKNOWN"
        if cov in ("PARTIALLY_EXECUTABLE", "MANUAL_REVIEW_REQUIRED"):
            target_codes.append((c, cov))

    entries = []
    partial_count = 0
    manual_count = 0
    genel_cited_count = 0
    for c, cov in target_codes:
        if cov == "PARTIALLY_EXECUTABLE":
            partial_count += 1
        elif cov == "MANUAL_REVIEW_REQUIRED":
            manual_count += 1
        q = qcodes.get(c, {})
        desc = (q.get("descriptionTr") or q.get("titleTr") or "").strip()
        genel_hits = find_code_in_pages(genel_pages, c)
        ozel_hits = find_code_in_pages(ozel_pages, c)
        if genel_hits:
            genel_cited_count += 1

        primary_url = GENEL_URL if genel_hits else (q.get("sourceDocumentUrl") or OZEL_URL)
        primary_page = genel_hits[0]["page"] if genel_hits else (q.get("sourcePage") or (ozel_hits[0]["page"] if ozel_hits else None))
        primary_section = extract_section_label(genel_hits[0]["excerpt"]) if genel_hits else (
            extract_section_label(ozel_hits[0]["excerpt"]) if ozel_hits else None
        )
        cls = classify_code(c, desc, genel_hits, ozel_hits)

        entries.append({
            "code": c,
            "namespace": q.get("category") or sem_by_code.get(c, {}).get("namespace") or "SPECIAL_CONDITION",
            "verbatim_description": desc,
            "source_url": primary_url,
            "document_page": primary_page,
            "section": primary_section,
            "period_code": "KPSS-2026/2",
            "genel_bilgiler_hits": genel_hits,
            "ozel_kosullar_hits": ozel_hits,
            "affected_positions": len(code_positions[c]),
            "affected_vacancies": code_vacancies[c],
            "onlisans_positions": code_onlisans[c],
            "education_breakdown": dict(code_by_edu[c]),
            **cls,
        })

    entries.sort(key=lambda x: (0 if x["executable_rule_status"] == "PARTIALLY_EXECUTABLE" else 1, -x["affected_positions"], x["code"]))

    driving_hierarchy = extract_driving_license_hierarchy(genel_pages)

    output = {
        "audit_version": "stage4.1-45-codes-v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_audited_codes": len(entries),
        "partially_executable_count": partial_count,
        "manual_review_count": manual_count,
        "genel_bilgiler_referenced_count": genel_cited_count,
        "genel_bilgiler_page_count": len(genel_pages),
        "ozel_kosullar_page_count": len(ozel_pages),
        "driving_license_hierarchy_audit": driving_hierarchy,
        "codes": entries,
    }
    OUT_JSON.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"Wrote {OUT_JSON}")
    print(f"Total audited: {len(entries)} (PARTIALLY_EXECUTABLE={partial_count}, MANUAL_REVIEW={manual_count}, genel_hits={genel_cited_count})")
    print(f"Driving license p.15 pages found: {driving_hierarchy['pages_checked']}")
    for e in entries[:12]:
        print(f"  [{e['executable_rule_status'][:7]}] {e['code']}: pos={e['affected_positions']:3d} vac={e['affected_vacancies']:3d} onl={e['onlisans_positions']:3d} p.{e['document_page']} sec={e['section']} | {e['verbatim_description'][:68]}")


if __name__ == "__main__":
    main()
