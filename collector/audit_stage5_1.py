#!/usr/bin/env python3
"""
Stage 5.1 Official Source & Regulation Candidate Audit (bounded, strict TLS, zero bypass).
Verifies reachability, redirects, HTTP status, and headers for expanded official Turkish
recruitment portals (police, military, gendarmerie, coast guard, ISKUR, specialized, mevzuat).
Never bypasses login, CAPTCHA, WAF, SSL errors, or rate limits.
"""
from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
OUT_PATH = ROOT / "data" / "stage5_1_source_and_regulation_audit.json"

CANDIDATE_SOURCES: list[dict[str, Any]] = [
    {"id": "iskur_kurum_disi", "name": "İŞKUR Kurum Dışı Kamu İşçi Alımı", "domain": "iskur.gov.tr", "category": "ISKUR", "url": "https://www.iskur.gov.tr/ilanlar/kurumdisi-kamu-isci-alim-ilanlari/", "target_interval_minutes": 30},
    {"id": "mevzuat", "name": "Cumhurbaşkanlığı Mevzuat Bilgi Sistemi", "domain": "mevzuat.gov.tr", "category": "REGULATION", "url": "https://www.mevzuat.gov.tr/", "target_interval_minutes": 1440},
    {"id": "egm", "name": "Emniyet Genel Müdürlüğü", "domain": "egm.gov.tr", "category": "POLICE", "url": "https://www.egm.gov.tr/", "target_interval_minutes": 30},
    {"id": "msb_main", "name": "Millî Savunma Bakanlığı", "domain": "msb.gov.tr", "category": "MILITARY", "url": "https://www.msb.gov.tr/", "target_interval_minutes": 60},
    {"id": "msu", "name": "Millî Savunma Üniversitesi", "domain": "msu.edu.tr", "category": "MILITARY", "url": "https://www.msu.edu.tr/", "target_interval_minutes": 60},
    {"id": "jsga", "name": "Jandarma ve Sahil Güvenlik Akademisi", "domain": "jsga.edu.tr", "category": "GENDARMERIE", "url": "https://www.jsga.edu.tr/", "target_interval_minutes": 60},
    {"id": "ptm_jandarma", "name": "Jandarma Personel Temin Sistemi", "domain": "ptm.jandarma.gov.tr", "category": "GENDARMERIE", "url": "https://ptm.jandarma.gov.tr/", "target_interval_minutes": 30},
    {"id": "sg", "name": "Sahil Güvenlik Komutanlığı", "domain": "sg.gov.tr", "category": "COAST_GUARD", "url": "https://www.sg.gov.tr/", "target_interval_minutes": 60},
    {"id": "cte_adalet", "name": "Ceza ve Tevkifevleri Genel Müdürlüğü (CTE)", "domain": "cte.adalet.gov.tr", "category": "SPECIALIZED", "url": "https://cte.adalet.gov.tr/", "target_interval_minutes": 60},
    {"id": "ticaret", "name": "Ticaret Bakanlığı (Gümrük Muhafaza vb.)", "domain": "ticaret.gov.tr", "category": "SPECIALIZED", "url": "https://www.ticaret.gov.tr/", "target_interval_minutes": 60},
    {"id": "afad", "name": "AFAD (Afet ve Acil Durum Yönetimi)", "domain": "afad.gov.tr", "category": "SPECIALIZED", "url": "https://www.afad.gov.tr/", "target_interval_minutes": 60},
]

OFFICIAL_REGULATIONS: list[dict[str, Any]] = [
    {
        "id": "egm_health_2018",
        "title": "Emniyet Teşkilatı Sağlık Şartları Yönetmeliği",
        "official_gazette": "03.01.2018 / 30290 (sonraki değişikliklerle konsolide)",
        "applies_to": ["POMEM", "PMYO", "PAEM", "BEKCI", "EGM"],
        "official_url": "https://www.mevzuat.gov.tr/",
        "summary_tr": "Polis okulları ve teşkilat giriş raporlarında tam teşekküllü hastane sağlık kurulu kararı ve A dilimi esas alınır. Kesin uygunluk yetkili sağlık kuruluşunca belirlenir.",
        "eyesight_fields_documented": ["visual_acuity", "refractive_error", "astigmatism", "color_vision", "eye_surgery_history"],
        "thresholds_invented": False,
        "medical_records_collected": False,
    },
    {
        "id": "tsk_jgk_sgk_health_2016",
        "title": "Türk Silahlı Kuvvetleri, Jandarma Genel Komutanlığı ve Sahil Güvenlik Komutanlığı Sağlık Yeteneği Yönetmeliği",
        "official_gazette": "BKK 2016/9431 (31.10.2016 tarihli karar; sonraki değişikliklerle konsolide)",
        "applies_to": ["SUBAY", "ASTSUBAY", "UZMAN_ERBAS", "SOZLESMELI_ER", "MSU", "JSGA", "JANDARMA", "SAHIL_GUVENLIK"],
        "official_url": "https://www.mevzuat.gov.tr/",
        "summary_tr": "MSB/TSK, Jandarma ve Sahil Güvenlik adayları ve öğrencileri için sınıf/branş bazlı sağlık yeteneği esaslarını düzenler. Kesin uygunluk yetkili sağlık kuruluşunca belirlenir.",
        "eyesight_fields_documented": ["visual_acuity", "refractive_error", "astigmatism", "color_vision", "eye_surgery_history"],
        "thresholds_invented": False,
        "medical_records_collected": False,
    },
]


def probe_source(item: dict[str, Any], timeout: int = 8) -> dict[str, Any]:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(
        item["url"],
        headers={"User-Agent": "LiyakatPublicRecruitmentMonitor/1.1 (+official-public-data-audit)"},
        method="GET",
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    result: dict[str, Any] = {
        **item,
        "last_attempted_verification": now_iso,
        "last_successful_verification": None,
        "http_status": None,
        "final_url": None,
        "etag_supported": False,
        "last_modified_supported": False,
        "status": "TEMPORARILY_UNAVAILABLE",
        "limitation": None,
    }
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            status = getattr(resp, "status", 200)
            result["http_status"] = status
            result["final_url"] = resp.geturl()
            result["etag_supported"] = bool(resp.headers.get("ETag"))
            result["last_modified_supported"] = bool(resp.headers.get("Last-Modified"))
            sample = resp.read(16384)
            if status == 200 and sample:
                result["status"] = "VERIFIED_PUBLIC_SOURCE"
                result["last_successful_verification"] = now_iso
                result["limitation"] = "HTTP 200 erişim doğrulandı; canlı ilan ayrıştırıcısı için kaynak şeması ayrıca doğrulanır."
            else:
                result["status"] = "VERIFICATION_REQUIRED"
                result["limitation"] = "Boş veya beklenmeyen yanıt gövdesi."
    except urllib.error.HTTPError as exc:
        result["http_status"] = exc.code
        if exc.code in (401, 403):
            result["status"] = "ACCESS_RESTRICTED"
            result["limitation"] = f"HTTP {exc.code} erişim kısıtı (WAF/oturum). Aşılmaz."
        else:
            result["status"] = "TEMPORARILY_UNAVAILABLE"
            result["limitation"] = f"HTTP {exc.code}"
    except ssl.SSLError as exc:
        result["status"] = "ACCESS_RESTRICTED"
        result["limitation"] = f"SSL doğrulama hatası ({type(exc).__name__}); TLS doğrulaması devre dışı bırakılmadı."
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in str(exc.reason):
            result["status"] = "ACCESS_RESTRICTED"
            result["limitation"] = f"SSL sertifika doğrulama hatası ({type(exc.reason).__name__}); TLS doğrulaması devre dışı bırakılmadı."
        else:
            result["status"] = "TEMPORARILY_UNAVAILABLE"
            result["limitation"] = f"URLError: {str(exc.reason)[:120]}"
    except Exception as exc:
        result["status"] = "TEMPORARILY_UNAVAILABLE"
        result["limitation"] = f"{type(exc).__name__}: {str(exc)[:120]}"
    return result


def main() -> None:
    results = [probe_source(src) for src in CANDIDATE_SOURCES]
    summary: dict[str, int] = {}
    for r in results:
        summary[r["status"]] = summary.get(r["status"], 0) + 1
    out = {
        "audit_version": "stage5.1-source-regulation-audit-v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "candidate_count": len(results),
        "status_summary": summary,
        "sources": results,
        "official_regulations": OFFICIAL_REGULATIONS,
        "notes": "Strict TLS, 8s timeout, zero login/WAF/CAPTCHA bypass. VERIFIED_PUBLIC_SOURCE does not claim parsed active announcements.",
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {OUT_PATH}")
    print("Status summary:", summary)
    for r in results:
        print(f"  {r['id']}: {r['status']} (http={r['http_status']}, lim={r['limitation']})")


if __name__ == "__main__":
    main()
