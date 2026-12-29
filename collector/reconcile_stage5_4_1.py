#!/usr/bin/env python3
"""
Aşama 5.4.1: İdempotent Veri Mutabakatı, Yeniden Sınıflandırma ve Kampanya Birleştirme Aracı.

Özellikler:
- Önbellekteki/daha önce içe aktarılmış TÜM duyuru ve pozisyonları yeniden işler (yalnızca gelecekteki
  çekimleri düzeltmekle kalmaz).
- İlgisiz haber, taziye/cenaze, ihale, kurum içi kura/unvan değişikliği ve doğrulanmamış
  gürültü kayıtlarını aktif fırsatlardan çıkarır; denetim izini (`removedInvalidRecords`) korur.
- Aşama 5.4.1 kapsamında 23.12.2026 tarihinde canlı resmi `.gov.tr` kaynaklarından doğrulanan
  5 üretim vakasını kesin kanıtlarıyla mutabakata bağlar:
  1. Sağlık Bakanlığı 8.939 sürekli işçi (Temizlik: 7.209, Güvenlik: 874, Klinik Destek: 856 = 8.939)
  2. EGM 16 sürekli işçi (PUBLIC_PERMANENT_WORKER, tek kampanya: 23 Kas + 11/15/18 Ara, APPLICATION_CLOSED)
  3. CTE 334 sözleşmeli personel (tek kampanya: 6 Haz + 28 Eki uzatma + 19 Kas sonuç, APPLICATION_CLOSED)
  4. Adalet Bakanlığı 18 sözleşmeli mühendis (KPSS-2026 P3 >= 60, 5 grup toplam 18, APPLICATION_OPEN)
  5. Adalet Bakanlığı 22 sözleşmeli bilişim personeli (2025/2026 P3 %70 + YDS %30 kuralı, 6 grup toplam 22)
- `monitor_state.json` içindeki geçersiz/bayat kayıtları temizler; eski kayıtların yeniden
  ortaya çıkmasını engeller.
- Tekrar çalıştırıldığında tamamen idempotenttir (aynı içerik özeti, sıfır çift sayım).

NOT: GitHub Actions workflow run #2'nin `liyakat_snapshot_v5.json.gz` çıktısı bu çalışma
alanında bulunmamaktadır; kullanıcı sağladığında `--input <path>` ile doğrudan işlenebilir.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collector.dedup_and_validation import (
    deduplicate_campaigns_globally,
    detect_event_identity_conflicts,
    enforce_referential_integrity,
    extract_genuine_verified_timestamp,
    has_explicit_time,
    is_valid_iso_timestamp,
    link_follow_up_events,
)
from collector.universal_classifier import (
    CLASSIFICATION_RULES_VERSION,
    EXCLUDED_NON_RECRUITMENT_EVENTS,
    FOLLOW_UP_EVENTS,
    classify_record,
    classify_triage_disposition,
    classify_unresolved_bucket,
    compute_campaign_state,
    evaluate_active_opportunity_gate,
    tr_lower,
)

ISTANBUL_TZ = timezone(timedelta(hours=3))
VERIFIED_AT_ISO = "2026-12-23T12:00:00+03:00"

# Arşivlenmiş resmî ÖSYM KPSS-2026/2 Genel Bilgiler PDF'inden doğrudan doğrulanan tarih kanıtı
KPSS_2026_2_DATE_EVIDENCE: dict[str, Any] = {
    "periodCode": "KPSS-2026/2",
    "applicationStartDateIso": "2026-12-17T00:00:00+03:00",
    "applicationDeadlineIso": "2026-12-24T23:59:59+03:00",
    "deadlineTimeVerified": True,
    "candidateInfoUpdateDeadlineIso": "2026-12-24T16:00:00+03:00",
    "candidateInfoUpdateNote": "Eğitim bilgisi güncelleme (tercih süresinin son günü saat 16.00) ile internetten tercih gönderme son saati (24 Aralık 2026 saat 23.59) birbirinden farklıdır.",
    "timezone": "Europe/Istanbul",
    "sourcePdfUrl": "https://dokuman.osym.gov.tr/web/2026/12/genel-bilgiler-60s0z5-16151004.pdf",
    "archivedFile": "collector/archive/osym_kpss_2026_2/genel-bilgiler-60s0z5-16151004.pdf",
    "archivedPdfSha256": "73c48b994589b5438acf9afb5ec6bb4b25f82ae86043fe6392eba3a3a33d4dd6",
    "page": 2,
    "clause": "3.1",
    "verbatimExcerpt": "Adaylar tercihlerini 17-24 Aralık 2026 tarihleri arasında internet yoluyla ÖSYM’ye gönderebileceklerdir. İnternetten tercih gönderme işlemleri 24 Aralık 2026 günü, saat 23.59’da sona erecektir. Bu süre kesinlikle uzatılmayacaktır.",
    "infoUpdatePage": 3,
    "infoUpdateExcerpt": "bilgi güncellemelerini (tercih süresinin son günü saat 16.00’ya kadar) ÖSYM Sınav Koordinatörlükleri/yetkili başvuru merkezlerinde yapabileceklerdir.",
    "verifiedAtIso": "2026-12-24T17:46:44+03:00",
}
DATA_DIR = ROOT / "data"
DEFAULT_INPUT = DATA_DIR / "liyakat_snapshot_v3.json.gz"
DEFAULT_OUTPUT = DATA_DIR / "liyakat_snapshot_v4_reconciled.json.gz"
DEFAULT_REPORT = DATA_DIR / "reconciliation_report_stage5_4_1.json"
DEFAULT_STATE = DATA_DIR / "monitor_state.json"


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _verified_stage541_campaigns(now_iso: str = VERIFIED_AT_ISO) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """23.12.2026 tarihinde canlı resmi .gov.tr HTML ve PDF kaynaklarından doğrulanmış kampanyalar.
    Yaşam döngüsü durumları ASLA sabit APPLICATION_OPEN yazılmaz; `now_iso` ve resmî tarihlerle dinamik hesaplanır.
    """
    def _dyn_fields(app_start: str, app_end: str, event: str = "ORIGINAL_RECRUITMENT") -> dict[str, Any]:
        cstate = compute_campaign_state(
            app_start=app_start,
            app_end=app_end,
            now_iso=now_iso,
            announcement_event=event,
        )
        lstate = (
            "ACTIVE" if cstate == "APPLICATION_OPEN"
            else ("UPCOMING" if cstate == "UPCOMING" else ("CLOSED" if cstate == "APPLICATION_CLOSED" else "DATE_UNKNOWN"))
        )
        atype = cstate if cstate in ("APPLICATION_OPEN", "APPLICATION_CLOSED") else ("APPLICATION_UPCOMING" if cstate == "UPCOMING" else "NEW_RECRUITMENT")
        return {
            "campaignState": cstate,
            "announcementType": atype,
            "lifecycleState": lstate,
            "status": lstate,
        }

    announcements: list[dict[str, Any]] = [
        # 1) Sağlık Bakanlığı 8.939 sürekli işçi (dinamik yaşam döngüsü)
        {
            "id": "saglik_2026_8939_surekli_isci",
            "sourceId": "saglik",
            "campaignId": "saglik_2026_8939_surekli_isci",
            "parentAnnouncementId": None,
            "officialInstitution": "T.C. Sağlık Bakanlığı",
            "institutionId": "saglik",
            "title": "Taşra Teşkilatı Hizmet Birimlerinde İstihdam Edilmek Üzere 8.939 Sürekli İşçi Alım İlanı",
            "summary": "4857 sayılı İş Kanunu kapsamında noter kurası ile 7.209 Temizlik Görevlisi, 874 Güvenlik Görevlisi (Silahsız) ve 856 Klinik Destek Elemanı (Hastane) olmak üzere toplam 8.939 sürekli işçi alımı. Kura: 02.02.2027 09.00-18.00 Ankara.",
            "publicationDate": "2026-12-22",
            "applicationStart": "2026-12-22",
            "applicationEnd": "2026-12-28",
            "applicationStartDateIso": "2026-12-22T00:00:00+03:00",
            "applicationDeadlineIso": "2026-12-28T23:59:59+03:00",
            "deadlineTimeVerified": False,
            "officialUrl": "https://yhgm.saglik.gov.tr/TR-129336/tasra-teskilati-hizmet-birimlerinde-istihdam-edilmek-uzere-8939-surekli-isci-alim-ilani.html",
            "officialAnnouncementUrl": "https://yhgm.saglik.gov.tr/TR-129336/tasra-teskilati-hizmet-birimlerinde-istihdam-edilmek-uzere-8939-surekli-isci-alim-ilani.html",
            "guidePdfUrl": "https://dosyamerkez.saglik.gov.tr/Eklenti/57088/0/ilan-metnipdf.pdf",
            "quotaPdfUrl": "https://dosyamerkez.saglik.gov.tr/Eklenti/57089/0/surekli-isci-kadro-ve-meslekler-listesipdf.pdf",
            "employmentType": "PUBLIC_PERMANENT_WORKER",
            "recruitmentMethod": "LOTTERY_BASED",
            "announcementEvent": "ORIGINAL_RECRUITMENT",
            **_dyn_fields("2026-12-22", "2026-12-28"),
            "totalQuota": 8939,
            "lotteryDate": "2027-02-02",
            "applicationChannel": "esube.iskur.gov.tr",
            "applicationInstructions": "Başvurular 22.12.2026 - 28.12.2026 tarihleri arasında İŞKUR e-Şube (esube.iskur.gov.tr) üzerinden çevrim içi yapılır.",
            "verificationStatus": "OFFICIAL_PDF_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
            "officialEvidence": {
                "officialAnnouncementUrl": "https://yhgm.saglik.gov.tr/TR-129336/tasra-teskilati-hizmet-birimlerinde-istihdam-edilmek-uzere-8939-surekli-isci-alim-ilani.html",
                "guidePdfUrl": "https://dosyamerkez.saglik.gov.tr/Eklenti/57088/0/ilan-metnipdf.pdf",
                "quotaPdfUrl": "https://dosyamerkez.saglik.gov.tr/Eklenti/57089/0/surekli-isci-kadro-ve-meslekler-listesipdf.pdf",
                "applicationDates": {"start": "2026-12-22", "end": "2026-12-28", "deadlineTimeVerified": False, "timezone": "Europe/Istanbul"},
                "applicationInstructions": "Başvurular 22.12.2026 - 28.12.2026 tarihleri arasında İŞKUR e-Şube (esube.iskur.gov.tr) üzerinden çevrim içi yapılır.",
                "quotaEvidence": {"totalQuota": 8939, "breakdown": {"TEMİZLİK GÖREVLİSİ": 7209, "GÜVENLİK GÖREVLİSİ (SİLAHSIZ)": 874, "KLİNİK DESTEK ELEMANI (HASTANE)": 856}},
                "kpssRuleType": "KPSS_FREE_VERIFIED",
                "mandatoryMinimumScore": None,
                "rankingRuleNote": "4857 sayılı İş Kanunu kapsamında noter kurası (KPSS puanı aranmaz).",
                "verificationTimestampIso": VERIFIED_AT_ISO,
            },
        },
        # 2) EGM 16 sürekli işçi — Tek kampanya (4 bağlı duyuru, APPLICATION_CLOSED, PUBLIC_PERMANENT_WORKER)
        {
            "id": "egm_2026_16_surekli_isci",
            "sourceId": "egm",
            "campaignId": "egm_2026_16_surekli_isci",
            "parentAnnouncementId": None,
            "officialInstitution": "Emniyet Genel Müdürlüğü",
            "institutionId": "egm",
            "title": "EGM Merkez ve Taşra Teşkilatında İstihdam Edilmek Üzere İŞKUR Aracılığıyla 16 Sürekli İşçi Alımı",
            "summary": "4857 sayılı İş Kanunu kapsamında sivil sürekli işçi alımı (polis alımı DEĞİLDİR). Başvurular 23.11.2026 - 27.11.2026 tarihleri arasında tamamlanmıştır. Evrak teslimi 23.11.2026 - 02.12.2026; kura 18.12.2026.",
            "publicationDate": "2026-11-23",
            "applicationStart": "2026-11-23",
            "applicationEnd": "2026-11-27",
            "officialUrl": "https://www.egm.gov.tr/egm-merkez-ve-tasra-teskilatinda-istihdam-edilmek-uzere-iskur-araciligiyla-16-surekli-isci-alimi",
            "employmentType": "PUBLIC_PERMANENT_WORKER",
            "recruitmentMethod": "LOTTERY_BASED",
            "announcementEvent": "ORIGINAL_RECRUITMENT",
            "campaignState": "APPLICATION_CLOSED",
            "announcementType": "APPLICATION_CLOSED",
            "lifecycleState": "CLOSED",
            "status": "CLOSED",
            "totalQuota": 16,
            "verificationStatus": "OFFICIAL_PAGE_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
        },
        {
            "id": "egm_2026_16_surekli_isci_kura_erteleme_20261211",
            "sourceId": "egm",
            "campaignId": "egm_2026_16_surekli_isci",
            "parentAnnouncementId": "egm_2026_16_surekli_isci",
            "officialInstitution": "Emniyet Genel Müdürlüğü",
            "institutionId": "egm",
            "title": "16 Sürekli İşçi Alımı Noter Kurası Hakkında (18.12.2026 tarihine ertelendi)",
            "summary": "23.11.2026 tarihli 16 sürekli işçi alımı kampanyasına bağlı kura tarih güncellemesi. Yeni alım değildir.",
            "publicationDate": "2026-12-11",
            "applicationStart": "2026-11-23",
            "applicationEnd": "2026-11-27",
            "officialUrl": "https://www.egm.gov.tr/egm-merkez-ve-tasra-teskilatinda-istihdam-edilmek-uzere-iskur-araciligiyla-16-surekli-isci-alimi-noter-kurasi-hakkinda",
            "employmentType": "PUBLIC_PERMANENT_WORKER",
            "recruitmentMethod": "LOTTERY_BASED",
            "announcementEvent": "LOTTERY_ANNOUNCEMENT",
            "campaignState": "APPLICATION_CLOSED",
            "announcementType": "LOTTERY_ANNOUNCEMENT",
            "lifecycleState": "CLOSED",
            "status": "CLOSED",
            "totalQuota": 0,
            "verificationStatus": "OFFICIAL_PAGE_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
        },
        {
            "id": "egm_2026_16_surekli_isci_sonuc_20261215",
            "sourceId": "egm",
            "campaignId": "egm_2026_16_surekli_isci",
            "parentAnnouncementId": "egm_2026_16_surekli_isci",
            "officialInstitution": "Emniyet Genel Müdürlüğü",
            "institutionId": "egm",
            "title": "16 Sürekli İşçi Alımı Başvuru Sonucu",
            "summary": "23.11.2026 tarihli 16 sürekli işçi alımı kampanyasına bağlı başvuru değerlendirme sonucu. Yeni alım değildir.",
            "publicationDate": "2026-12-15",
            "applicationStart": "2026-11-23",
            "applicationEnd": "2026-11-27",
            "officialUrl": "https://www.egm.gov.tr/egm-merkez-ve-tasra-teskilatinda-istihdam-edilmek-uzere-iskur-araciligiyla-16-surekli-isci-alimi-sonucu",
            "employmentType": "PUBLIC_PERMANENT_WORKER",
            "recruitmentMethod": "LOTTERY_BASED",
            "announcementEvent": "EXAMINATION_RESULT",
            "campaignState": "APPLICATION_CLOSED",
            "announcementType": "APPLICATION_RESULTS",
            "lifecycleState": "CLOSED",
            "status": "CLOSED",
            "totalQuota": 0,
            "verificationStatus": "OFFICIAL_PAGE_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
        },
        {
            "id": "egm_2026_16_surekli_isci_kura_sonuc_20261218",
            "sourceId": "egm",
            "campaignId": "egm_2026_16_surekli_isci",
            "parentAnnouncementId": "egm_2026_16_surekli_isci",
            "officialInstitution": "Emniyet Genel Müdürlüğü",
            "institutionId": "egm",
            "title": "16 Sürekli İşçi Alımı Noter Kura Sonucu",
            "summary": "23.11.2026 tarihli 16 sürekli işçi alımı kampanyasına bağlı nihai noter kura sonucu. Yeni alım değildir.",
            "publicationDate": "2026-12-18",
            "applicationStart": "2026-11-23",
            "applicationEnd": "2026-11-27",
            "officialUrl": "https://www.egm.gov.tr/egm-merkez-ve-tasra-teskilatinda-istihdam-edilmek-uzere-iskur-araciligiyla-16-surekli-isci-alimi-noter-kura-sonucu",
            "employmentType": "PUBLIC_PERMANENT_WORKER",
            "recruitmentMethod": "LOTTERY_BASED",
            "announcementEvent": "LOTTERY_RESULT",
            "campaignState": "APPLICATION_CLOSED",
            "announcementType": "LOTTERY_RESULTS",
            "lifecycleState": "CLOSED",
            "status": "CLOSED",
            "totalQuota": 0,
            "verificationStatus": "OFFICIAL_PAGE_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
        },
        # 3) CTE 334 sözleşmeli personel — Tek kampanya (uzatma + sonuç, APPLICATION_CLOSED)
        {
            "id": "cte_2026_334_sozlesmeli",
            "sourceId": "cte",
            "campaignId": "cte_2026_334_sozlesmeli",
            "parentAnnouncementId": None,
            "officialInstitution": "Ceza ve Tevkifevleri Genel Müdürlüğü",
            "institutionId": "cte",
            "title": "334 Sözleşmeli Personel Alımı (Psikolog, Veteriner Hekim, Mühendis, Diyetisyen, Fizyoterapist, Çocuk Gelişimcisi, Mimar)",
            "summary": "06.06.2026 tarihinde yayımlanan 334 sözleşmeli personel alımı. Sözlü sınav sonuçları 01.10.2026; tercih uzatma bitişi 06.11.2026 23:59; yerleştirme sonuçları 19.11.2026.",
            "publicationDate": "2026-06-06",
            "applicationStart": "2026-10-19",
            "applicationEnd": "2026-11-06T23:59:00+03:00",
            "officialUrl": "https://cte.adalet.gov.tr/Home/SayfaDetay/334-sozlesmeli-personel-yerlestirme-sonuclarina-iliskin-duyuru19112026033155",
            "employmentType": "CONTRACTED_PUBLIC_PERSONNEL",
            "recruitmentMethod": "ORAL_EXAM",
            "announcementEvent": "ORIGINAL_RECRUITMENT",
            "campaignState": "APPLICATION_CLOSED",
            "announcementType": "APPLICATION_CLOSED",
            "lifecycleState": "CLOSED",
            "status": "CLOSED",
            "totalQuota": 334,
            "verificationStatus": "OFFICIAL_PAGE_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
        },
        {
            "id": "cte_2026_334_sozlesmeli_uzatma_20261028",
            "sourceId": "cte",
            "campaignId": "cte_2026_334_sozlesmeli",
            "parentAnnouncementId": "cte_2026_334_sozlesmeli",
            "officialInstitution": "Ceza ve Tevkifevleri Genel Müdürlüğü",
            "institutionId": "cte",
            "title": "334 Sözleşmeli Personel Alımı Tercih Süresinin Uzatılmasına İlişkin Duyuru (06.11.2026 23:59)",
            "summary": "334 sözleşmeli personel kampanyasının tercih bitiş tarihi 06.11.2026 saat 23:59'a uzatılmıştır. Yeni kadro değildir.",
            "publicationDate": "2026-10-28",
            "applicationStart": "2026-10-19",
            "applicationEnd": "2026-11-06T23:59:00+03:00",
            "officialUrl": "https://cte.adalet.gov.tr/Home/SayfaDetay/334-sozlesmeli-personel-alimi-tercih-suresinin-uzatilmasina-iliskin-duyuru28102026043902",
            "employmentType": "CONTRACTED_PUBLIC_PERSONNEL",
            "recruitmentMethod": "ORAL_EXAM",
            "announcementEvent": "DEADLINE_EXTENSION",
            "campaignState": "APPLICATION_CLOSED",
            "announcementType": "DEADLINE_EXTENSION",
            "lifecycleState": "CLOSED",
            "status": "CLOSED",
            "totalQuota": 0,
            "verificationStatus": "OFFICIAL_PAGE_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
        },
        {
            "id": "cte_2026_334_sozlesmeli_sonuc_20261119",
            "sourceId": "cte",
            "campaignId": "cte_2026_334_sozlesmeli",
            "parentAnnouncementId": "cte_2026_334_sozlesmeli",
            "officialInstitution": "Ceza ve Tevkifevleri Genel Müdürlüğü",
            "institutionId": "cte",
            "title": "334 Sözleşmeli Personel Yerleştirme Sonuçlarına İlişkin Duyuru",
            "summary": "334 sözleşmeli personel kampanyasının nihai yerleştirme sonuçları. Yeni kadro değildir.",
            "publicationDate": "2026-11-19",
            "applicationStart": "2026-10-19",
            "applicationEnd": "2026-11-06T23:59:00+03:00",
            "officialUrl": "https://cte.adalet.gov.tr/Home/SayfaDetay/334-sozlesmeli-personel-yerlestirme-sonuclarina-iliskin-duyuru19112026033155",
            "employmentType": "CONTRACTED_PUBLIC_PERSONNEL",
            "recruitmentMethod": "ORAL_EXAM",
            "announcementEvent": "FINAL_PLACEMENT_RESULT",
            "campaignState": "APPLICATION_CLOSED",
            "announcementType": "FINAL_PLACEMENT_RESULTS",
            "lifecycleState": "CLOSED",
            "status": "CLOSED",
            "totalQuota": 0,
            "verificationStatus": "OFFICIAL_PAGE_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
        },
        # 4) Adalet Bakanlığı 18 sözleşmeli mühendis (dinamik yaşam döngüsü, KPSS-2026 P3 >= 60 zorunlu taban puan)
        {
            "id": "adalet_2026_18_muhendis",
            "sourceId": "adalet",
            "campaignId": "adalet_2026_18_muhendis",
            "parentAnnouncementId": None,
            "officialInstitution": "T.C. Adalet Bakanlığı",
            "institutionId": "adalet",
            "title": "2026 Yılı Sözleşmeli Mühendis Alımı İlanı (18 Pozisyon)",
            "summary": "KPSS-2026 P3 puan türünden en az 60 puan şartı ile Kariyer Kapısı üzerinden 15.12.2026 - 29.12.2026 23:59:59 tarihleri arasında 5 grupta toplam 18 sözleşmeli mühendis alımı.",
            "publicationDate": "2026-12-14",
            "applicationStart": "2026-12-15",
            "applicationEnd": "2026-12-29T23:59:59+03:00",
            "applicationStartDateIso": "2026-12-15T00:00:00+03:00",
            "applicationDeadlineIso": "2026-12-29T23:59:59+03:00",
            "deadlineTimeVerified": True,
            "officialUrl": "https://pgm.adalet.gov.tr/Home/SayfaDetay/2026-yili-sozlesmeli-muhendis-alimi-ilani14122026041148",
            "officialAnnouncementUrl": "https://pgm.adalet.gov.tr/Home/SayfaDetay/2026-yili-sozlesmeli-muhendis-alimi-ilani14122026041148",
            "guidePdfUrl": "https://pgm.adalet.gov.tr/Resimler/SayfaDokuman/141220261612072026sozlesmelimuhendiseklistesi.pdf",
            "employmentType": "CONTRACTED_PUBLIC_PERSONNEL",
            "recruitmentMethod": "ORAL_EXAM",
            "announcementEvent": "ORIGINAL_RECRUITMENT",
            **_dyn_fields("2026-12-15", "2026-12-29T23:59:59+03:00"),
            "totalQuota": 18,
            "applicationChannel": "Kariyer Kapısı (isealimkariyerkapisi.cbiko.gov.tr)",
            "applicationInstructions": "Başvurular 15.12.2026 - 29.12.2026 saat 23:59:59'a kadar Kariyer Kapısı (isealimkariyerkapisi.cbiko.gov.tr) üzerinden e-Devlet ile yapılır.",
            "verificationStatus": "OFFICIAL_PDF_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
            "officialEvidence": {
                "officialAnnouncementUrl": "https://pgm.adalet.gov.tr/Home/SayfaDetay/2026-yili-sozlesmeli-muhendis-alimi-ilani14122026041148",
                "guidePdfUrl": "https://pgm.adalet.gov.tr/Resimler/SayfaDokuman/141220261612072026sozlesmelimuhendiseklistesi.pdf",
                "applicationDates": {"start": "2026-12-15", "end": "2026-12-29T23:59:59+03:00", "deadlineTimeVerified": True, "timezone": "Europe/Istanbul"},
                "applicationInstructions": "Başvurular 15.12.2026 - 29.12.2026 saat 23:59:59'a kadar Kariyer Kapısı (isealimkariyerkapisi.cbiko.gov.tr) üzerinden e-Devlet ile yapılır.",
                "quotaEvidence": {"totalQuota": 18, "breakdown": {"A": 2, "B": 4, "C": 1, "D": 7, "E": 4}},
                "kpssRuleType": "MANDATORY_MINIMUM_SCORE",
                "kpssType": "KPSSP3",
                "kpssExamYear": 2026,
                "mandatoryMinimumScore": 60.0,
                "rankingRuleNote": "Başvuru için KPSS-2026 P3 puan türünden en az 60 zorunlu taban puan şartı aranır.",
                "verificationTimestampIso": VERIFIED_AT_ISO,
            },
        },
        # 5) Adalet Bakanlığı 22 sözleşmeli bilişim personeli (dinamik yaşam döngüsü, 2025/2026 P3 %70 + YDS %30 sıralama kuralı)
        {
            "id": "adalet_2026_22_bilisim",
            "sourceId": "adalet",
            "campaignId": "adalet_2026_22_bilisim",
            "parentAnnouncementId": None,
            "officialInstitution": "T.C. Adalet Bakanlığı",
            "institutionId": "adalet",
            "title": "2026 Yılı Sözleşmeli Bilişim Personeli Alımı İlanı (22 Pozisyon)",
            "summary": "375 sayılı KHK ek 6. madde kapsamında 6 grupta toplam 22 sözleşmeli bilişim personeli alımı. Sıralama: 2025 veya 2026 KPSSP3 %70 + YDS/dengi %30 (KPSS olmayan/70 altı 70 sayılır; YDS olmayan 0 sayılır). Başvuru: 15.12.2026 - 29.12.2026 23:59:59 Kariyer Kapısı.",
            "publicationDate": "2026-12-14",
            "applicationStart": "2026-12-15",
            "applicationEnd": "2026-12-29T23:59:59+03:00",
            "applicationStartDateIso": "2026-12-15T00:00:00+03:00",
            "applicationDeadlineIso": "2026-12-29T23:59:59+03:00",
            "deadlineTimeVerified": True,
            "officialUrl": "https://pgm.adalet.gov.tr/Home/SayfaDetay/sozlesmeli-bilisim-personeli-alimi-ilani14122026022516",
            "officialAnnouncementUrl": "https://pgm.adalet.gov.tr/Home/SayfaDetay/sozlesmeli-bilisim-personeli-alimi-ilani14122026022516",
            "guidePdfUrl": "https://pgm.adalet.gov.tr/Resimler/SayfaDokuman/141220261425512026sozlemeslibilisimilanekliste.pdf",
            "employmentType": "CONTRACTED_PUBLIC_PERSONNEL",
            "recruitmentMethod": "WRITTEN_AND_ORAL_EXAM",
            "announcementEvent": "ORIGINAL_RECRUITMENT",
            **_dyn_fields("2026-12-15", "2026-12-29T23:59:59+03:00"),
            "totalQuota": 22,
            "applicationChannel": "Kariyer Kapısı (isealimkariyerkapisi.cbiko.gov.tr)",
            "applicationInstructions": "Başvurular 15.12.2026 - 29.12.2026 saat 23:59:59'a kadar Kariyer Kapısı (isealimkariyerkapisi.cbiko.gov.tr) üzerinden e-Devlet ile yapılır.",
            "verificationStatus": "OFFICIAL_PDF_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
            "officialEvidence": {
                "officialAnnouncementUrl": "https://pgm.adalet.gov.tr/Home/SayfaDetay/sozlesmeli-bilisim-personeli-alimi-ilani14122026022516",
                "guidePdfUrl": "https://pgm.adalet.gov.tr/Resimler/SayfaDokuman/141220261425512026sozlemeslibilisimilanekliste.pdf",
                "applicationDates": {"start": "2026-12-15", "end": "2026-12-29T23:59:59+03:00", "deadlineTimeVerified": True, "timezone": "Europe/Istanbul"},
                "applicationInstructions": "Başvurular 15.12.2026 - 29.12.2026 saat 23:59:59'a kadar Kariyer Kapısı (isealimkariyerkapisi.cbiko.gov.tr) üzerinden e-Devlet ile yapılır.",
                "quotaEvidence": {"totalQuota": 22, "breakdown": {"B-1": 2, "B-2": 2, "C-1": 5, "C-2": 6, "D-1": 3, "D-2": 4}},
                "kpssRuleType": "RANKING_FORMULA_DEFAULT_70",
                "kpssType": "KPSSP3",
                "kpssExamYears": [2025, 2026],
                "mandatoryMinimumScore": None,
                "rankingRuleNote": "Zorunlu asgari KPSS barajı yoktur; sıralamada 2025/2026 KPSSP3 %70 + YDS/dengi %30 kullanılır (KPSS olmayan veya 70 altı adayların puanı 70 kabul edilir; YDS olmayan 0 kabul edilir).",
                "verificationTimestampIso": VERIFIED_AT_ISO,
            },
        },
    ]

    positions: list[dict[str, Any]] = [
        # Sağlık 8.939 (7.209 + 874 + 856 = 8.939)
        {
            "id": "saglik_2026_8939_temizlik",
            "announcementId": "saglik_2026_8939_surekli_isci",
            "campaignId": "saglik_2026_8939_surekli_isci",
            "institution": "T.C. Sağlık Bakanlığı",
            "title": "TEMİZLİK GÖREVLİSİ",
            "city": "Türkiye Geneli (81 İl)",
            "quota": 7209,
            "educationLevels": ["HIGH_SCHOOL", "PRIMARY"],
            "employmentType": "PUBLIC_PERMANENT_WORKER",
            "recruitmentMethod": "LOTTERY_BASED",
            "kpssType": None,
            "kpssStatus": "KPSS_FREE_VERIFIED",
            "kpssExamYear": None,
            "minimumScore": None,
            "qualificationCodes": [],
            "specialConditions": ["4857 sayılı İş Kanunu kapsamında noter kurası (02.02.2027).", "Başvuru: İŞKUR e-Şube (22.12.2026 - 28.12.2026)."],
            "verificationStatus": "OFFICIAL_PDF_VERIFIED",
            "sourceUrl": "https://dosyamerkez.saglik.gov.tr/Eklenti/57089/0/surekli-isci-kadro-ve-meslekler-listesipdf.pdf",
        },
        {
            "id": "saglik_2026_8939_guvenlik",
            "announcementId": "saglik_2026_8939_surekli_isci",
            "campaignId": "saglik_2026_8939_surekli_isci",
            "institution": "T.C. Sağlık Bakanlığı",
            "title": "GÜVENLİK GÖREVLİSİ (SİLAHSIZ)",
            "city": "Türkiye Geneli",
            "quota": 874,
            "educationLevels": ["HIGH_SCHOOL", "ASSOCIATE", "BACHELOR"],
            "employmentType": "PUBLIC_PERMANENT_WORKER",
            "recruitmentMethod": "LOTTERY_BASED",
            "kpssType": None,
            "kpssStatus": "KPSS_FREE_VERIFIED",
            "kpssExamYear": None,
            "minimumScore": None,
            "qualificationCodes": [],
            "specialConditions": ["Geçerli özel güvenlik kimlik kartı (silahsız) şartı resmi ilan metninden kontrol edilmelidir.", "Noter kurası (02.02.2027)."],
            "verificationStatus": "OFFICIAL_PDF_VERIFIED",
            "sourceUrl": "https://dosyamerkez.saglik.gov.tr/Eklenti/57089/0/surekli-isci-kadro-ve-meslekler-listesipdf.pdf",
        },
        {
            "id": "saglik_2026_8939_klinik_destek",
            "announcementId": "saglik_2026_8939_surekli_isci",
            "campaignId": "saglik_2026_8939_surekli_isci",
            "institution": "T.C. Sağlık Bakanlığı",
            "title": "KLİNİK DESTEK ELEMANI (HASTANE)",
            "city": "Türkiye Geneli",
            "quota": 856,
            "educationLevels": ["HIGH_SCHOOL", "ASSOCIATE"],
            "employmentType": "PUBLIC_PERMANENT_WORKER",
            "recruitmentMethod": "LOTTERY_BASED",
            "kpssType": None,
            "kpssStatus": "KPSS_FREE_VERIFIED",
            "kpssExamYear": None,
            "minimumScore": None,
            "qualificationCodes": [],
            "specialConditions": ["İlgili sağlık hizmetleri/klinik destek öğrenim şartı resmi ilan metninden kontrol edilmelidir.", "Noter kurası (02.02.2027)."],
            "verificationStatus": "OFFICIAL_PDF_VERIFIED",
            "sourceUrl": "https://dosyamerkez.saglik.gov.tr/Eklenti/57089/0/surekli-isci-kadro-ve-meslekler-listesipdf.pdf",
        },
        # EGM 16 sürekli işçi (CLOSED, tek kota = 16, PUBLIC_PERMANENT_WORKER)
        {
            "id": "egm_2026_16_surekli_isci_pos",
            "announcementId": "egm_2026_16_surekli_isci",
            "campaignId": "egm_2026_16_surekli_isci",
            "institution": "Emniyet Genel Müdürlüğü",
            "title": "Sürekli İşçi (4857 Sayılı İş Kanunu — Merkez ve Taşra)",
            "city": "Çeşitli İller",
            "quota": 16,
            "educationLevels": [],
            "employmentType": "PUBLIC_PERMANENT_WORKER",
            "recruitmentMethod": "LOTTERY_BASED",
            "kpssType": None,
            "kpssStatus": "UNKNOWN",
            "kpssExamYear": None,
            "minimumScore": None,
            "qualificationCodes": [],
            "specialConditions": ["Başvuru süresi 27.11.2026 tarihinde sona ermiştir (arşiv kaydı)."],
            "verificationStatus": "OFFICIAL_PAGE_VERIFIED",
            "sourceUrl": "https://www.egm.gov.tr/egm-merkez-ve-tasra-teskilatinda-istihdam-edilmek-uzere-iskur-araciligiyla-16-surekli-isci-alimi",
        },
        # CTE 334 sözleşmeli personel (CLOSED, tek kota = 334)
        {
            "id": "cte_2026_334_sozlesmeli_pos",
            "announcementId": "cte_2026_334_sozlesmeli",
            "campaignId": "cte_2026_334_sozlesmeli",
            "institution": "Ceza ve Tevkifevleri Genel Müdürlüğü",
            "title": "Sözleşmeli Personel (Psikolog, Veteriner Hekim, Mühendis, Diyetisyen, Fizyoterapist, Çocuk Gelişimcisi, Mimar)",
            "city": "Türkiye Geneli",
            "quota": 334,
            "educationLevels": ["BACHELOR"],
            "employmentType": "CONTRACTED_PUBLIC_PERSONNEL",
            "recruitmentMethod": "ORAL_EXAM",
            "kpssType": None,
            "kpssStatus": "UNKNOWN",
            "kpssExamYear": None,
            "minimumScore": None,
            "qualificationCodes": [],
            "specialConditions": ["Tercih uzatma bitişi: 06.11.2026 23:59; sonuç ilanı: 19.11.2026 (arşiv kaydı)."],
            "verificationStatus": "OFFICIAL_PAGE_VERIFIED",
            "sourceUrl": "https://cte.adalet.gov.tr/Home/SayfaDetay/334-sozlesmeli-personel-yerlestirme-sonuclarina-iliskin-duyuru19112026033155",
        },
        # Adalet Bakanlığı 18 sözleşmeli mühendis (2+4+1+7+4 = 18, KPSS-2026 P3 >= 60)
        *[
            {
                "id": f"adalet_2026_18_muhendis_{grp.lower()}",
                "announcementId": "adalet_2026_18_muhendis",
                "campaignId": "adalet_2026_18_muhendis",
                "institution": "T.C. Adalet Bakanlığı",
                "title": f"Sözleşmeli Mühendis — Grup {grp}: {label}",
                "city": "Ankara (Merkez Teşkilatı)",
                "quota": quota,
                "educationLevels": ["BACHELOR"],
                "employmentType": "CONTRACTED_PUBLIC_PERSONNEL",
                "recruitmentMethod": "ORAL_EXAM",
                "kpssType": "KPSSP3",
                "kpssStatus": "KPSS_REQUIRED",
                "kpssExamYear": 2026,
                "minimumScore": 60.0,
                "qualificationCodes": [],
                "specialConditions": [
                    "KPSS-2026 P3 puan türünden en az 60 puan.",
                    "Brüt ücret tavan katı: 1,9 kata kadar.",
                    "Başvuru: 15.12.2026 - 29.12.2026 23:59:59 (Kariyer Kapısı).",
                ],
                "verificationStatus": "OFFICIAL_PDF_VERIFIED",
                "sourceUrl": "https://pgm.adalet.gov.tr/Resimler/SayfaDokuman/141220261612072026sozlesmelimuhendiseklistesi.pdf",
            }
            for grp, label, quota in [
                ("A", "Yazılım Test Uzmanı", 2),
                ("B", "Java Yazılım Geliştirme Uzmanı", 4),
                ("C", "Mobil Uygulama Geliştirme Uzmanı", 1),
                ("D", "Ağ ve Sistem / Bilgi Güvenliği / SEGBİS / Enerji", 7),
                ("E", "İş Analisti", 4),
            ]
        ],
        # Adalet Bakanlığı 22 sözleşmeli bilişim personeli (2+2+5+6+3+4 = 22)
        *[
            {
                "id": f"adalet_2026_22_bilisim_{grp.lower().replace('-', '_')}",
                "announcementId": "adalet_2026_22_bilisim",
                "campaignId": "adalet_2026_22_bilisim",
                "institution": "T.C. Adalet Bakanlığı",
                "title": f"Sözleşmeli Bilişim Personeli — Grup {grp} ({mult}x)",
                "city": "Ankara (Bilgi İşlem Genel Müdürlüğü)",
                "quota": quota,
                "educationLevels": ["BACHELOR"],
                "employmentType": "CONTRACTED_PUBLIC_PERSONNEL",
                "recruitmentMethod": "WRITTEN_AND_ORAL_EXAM",
                "kpssType": "KPSSP3",
                "kpssStatus": "KPSS_RANKING_DEFAULT_70_RULE",
                "kpssExamYear": 2026,
                "minimumScore": None,
                "qualificationCodes": [],
                "specialConditions": [
                    "2025 veya 2026 KPSSP3 %70 + YDS/dengi %30 sıralaması (KPSS olmayan veya 70 altı adaylar 70 kabul edilir; YDS olmayan 0 kabul edilir).",
                    f"En az {exp} yıl mesleki tecrübe ve en az 2 güncel programlama dili bilgisi.",
                    "Başvuru: 15.12.2026 - 29.12.2026 23:59:59 (Kariyer Kapısı).",
                ],
                "verificationStatus": "OFFICIAL_PDF_VERIFIED",
                "sourceUrl": "https://pgm.adalet.gov.tr/Resimler/SayfaDokuman/141220261425512026sozlemeslibilisimilanekliste.pdf",
            }
            for grp, mult, exp, quota in [
                ("B-1", 4, 5, 2),
                ("B-2", 4, 5, 2),
                ("C-1", 3, 5, 5),
                ("C-2", 3, 5, 6),
                ("D-1", 2, 3, 3),
                ("D-2", 2, 3, 4),
            ]
        ],
    ]
    return announcements, positions


def _is_known_replaced_id(ann: dict[str, Any]) -> bool:
    aid = str(ann.get("id", ""))
    title_low = tr_lower(str(ann.get("title", "")))
    url_low = tr_lower(str(ann.get("officialUrl", "")))
    if aid in {
        "saglik_2026_8939_surekli_isci",
        "egm_2026_16_surekli_isci",
        "egm_2026_16_surekli_isci_kura_erteleme_20261211",
        "egm_2026_16_surekli_isci_sonuc_20261215",
        "egm_2026_16_surekli_isci_kura_sonuc_20261218",
        "cte_2026_334_sozlesmeli",
        "cte_2026_334_sozlesmeli_uzatma_20261028",
        "cte_2026_334_sozlesmeli_sonuc_20261119",
        "adalet_2026_18_muhendis",
        "adalet_2026_22_bilisim",
    }:
        return True
    if "8.939" in title_low or "8939" in title_low or "939 sürekli işçi" in title_low:
        return True
    if "16 sürekli işçi" in title_low or "16-surekli-isci" in url_low:
        return True
    if "334 sözleşmeli" in title_low or "334-sozlesmeli" in url_low:
        return True
    if "sözleşmeli mühendis" in title_low and "adalet" in tr_lower(str(ann.get("officialInstitution", ""))):
        return True
    if "bilişim personeli" in title_low and "adalet" in tr_lower(str(ann.get("officialInstitution", ""))):
        return True
    if aid in {"adalet_9c2435c0a657ba23f86144b1", "adalet_ea3632af67442ce894008567"}:
        return True
    return False


def _is_kpss_2026_2_announcement(ann: dict[str, Any]) -> bool:
    aid = str(ann.get("id") or "").lower()
    title_l = tr_lower(str(ann.get("title") or ""))
    url_l = tr_lower(str(ann.get("officialAnnouncementUrl") or ann.get("officialUrl") or ""))
    sid = str(ann.get("sourceId") or ann.get("source_id") or "").lower()
    is_osym = sid.startswith("osym") or aid.startswith("osym_") or "osym.gov.tr" in url_l
    if not is_osym:
        return False
    if aid == "osym_kpss_2026_2":
        return True
    if "kpss-2026/2" in title_l or "kpss 2026/2" in title_l or "kpss-20262" in url_l:
        return True
    return False


def reconcile_snapshot_data(
    snap_data: dict[str, Any],
    now_iso: str = VERIFIED_AT_ISO,
    excluded_tombstones: set[str] | None = None,
    include_verified_campaigns: bool = True,
    prior_removed_records: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    from collector.stage58 import is_stage58_listing, enforce_listing_review
    from collector.sbb_adapter import is_sbb_listing, enforce_sbb_review
    orig_anns = list(snap_data.get("announcements", []))
    orig_pos = list(snap_data.get("positions", []))
    tombstones = set(excluded_tombstones or set())

    kept_anns: list[dict[str, Any]] = []
    removed_invalid: list[dict[str, Any]] = []
    replaced_by_verified: list[str] = []
    removed_ann_ids: set[str] = set()
    replaced_ann_ids: set[str] = set()

    for raw_ann in orig_anns:
        aid = str(raw_ann.get("id", ""))
        if aid and aid in tombstones:
            removed_ann_ids.add(aid)
            removed_invalid.append({
                "id": aid,
                "title": raw_ann.get("title"),
                "institution": raw_ann.get("officialInstitution"),
                "reason": "TOMBSTONED_STALE_RECORD",
            })
            continue
        if is_sbb_listing(raw_ann):
            updated = dict(raw_ann)
            enforce_sbb_review(updated, now_iso)
            kept_anns.append(updated)
            continue
        if is_stage58_listing(raw_ann):
            updated = dict(raw_ann)
            enforce_listing_review(updated, now_iso)
            kept_anns.append(updated)
            continue
        if include_verified_campaigns and _is_known_replaced_id(raw_ann):
            replaced_ann_ids.add(aid)
            replaced_by_verified.append(aid)
            continue

        raw_start = raw_ann.get("applicationStartDateIso") or raw_ann.get("applicationStart")
        raw_end = raw_ann.get("applicationDeadlineIso") or raw_ann.get("applicationEnd")
        if _is_kpss_2026_2_announcement(raw_ann):
            # Arşivlenmiş resmî kılavuzdan doğrulanmış tarihleri geri yükle (bilgi güncelleme 16:00 != tercih sonu 23:59)
            raw_start = KPSS_2026_2_DATE_EVIDENCE["applicationStartDateIso"]
            raw_end = KPSS_2026_2_DATE_EVIDENCE["applicationDeadlineIso"]

        explicit_state = (
            "CANCELLED"
            if (raw_ann.get("isCancelled") or raw_ann.get("lifecycleState") == "CANCELLED")
            else raw_ann.get("campaignState")
        )
        cls = classify_record(
            title=str(raw_ann.get("title", "")),
            institution=str(raw_ann.get("officialInstitution", "")),
            source_id=str(raw_ann.get("sourceId", "")),
            body_snippet=str(raw_ann.get("summary", "")),
            app_start=raw_start,
            app_end=raw_end,
            now_iso=now_iso,
            explicit_campaign_state=explicit_state,
            url=str(raw_ann.get("officialAnnouncementUrl") or raw_ann.get("officialUrl") or ""),
            official_documents=[
                str(u) for u in (
                    raw_ann.get("guidePdfUrl"),
                    raw_ann.get("quotaPdfUrl"),
                    raw_ann.get("originalDocumentUrl"),
                ) if u
            ],
            application_instructions=str(
                raw_ann.get("applicationInstructions")
                or raw_ann.get("applicationChannel")
                or ""
            ),
            eligibility_requirements=str(raw_ann.get("eligibilityRequirements") or ""),
            quota=int(raw_ann["totalQuota"]) if raw_ann.get("totalQuota") is not None else None,
            parent_announcement_id=raw_ann.get("parentAnnouncementId") or raw_ann.get("linkedRecruitmentId"),
        )

        # İlgisiz haber / taziye / ihale / kurum içi yer değiştirme / mevcut personel tebligatı / mevzuat / genel portal sayfası
        if cls["isExcludedNonRecruitment"]:
            removed_ann_ids.add(aid)
            removed_invalid.append({
                "id": aid,
                "title": raw_ann.get("title"),
                "institution": raw_ann.get("officialInstitution"),
                "reason": cls["announcementEvent"],
                "universalCategory": cls["universalCategory"],
                "triageDisposition": cls["triageDisposition"],
                "quarantineReason": cls["quarantineReason"],
                "officialUrl": str(raw_ann.get("officialAnnouncementUrl") or raw_ann.get("officialUrl") or ""),
            })
            continue

        updated = dict(raw_ann)
        updated["institutionId"] = cls["institutionId"]
        updated["officialInstitution"] = cls["officialInstitution"]
        updated["employmentType"] = cls["employmentType"]
        updated["recruitmentMethod"] = cls["recruitmentMethod"]
        updated["announcementEvent"] = cls["announcementEvent"]
        updated["universalCategory"] = cls["universalCategory"]
        updated["campaignState"] = cls["campaignState"]
        updated["announcementType"] = cls["announcementType"]
        updated["triageDisposition"] = cls["triageDisposition"]
        updated["quarantineReason"] = cls["quarantineReason"]
        updated["classificationEvidence"] = cls["classificationEvidence"]
        updated["classificationRulesVersion"] = CLASSIFICATION_RULES_VERSION
        updated.setdefault("parentAnnouncementId", None)

        if _is_kpss_2026_2_announcement(updated) and cls["announcementEvent"] == "ORIGINAL_RECRUITMENT":
            existing_valid_ts = (
                str(updated["lastVerifiedIso"]).strip()
                if is_valid_iso_timestamp(updated.get("lastVerifiedIso"))
                else None
            )
            verified_pdf_ts = existing_valid_ts or KPSS_2026_2_DATE_EVIDENCE["verifiedAtIso"]
            updated["applicationStart"] = raw_start
            updated["applicationEnd"] = raw_end
            updated["applicationStartDateIso"] = raw_start
            updated["applicationDeadlineIso"] = raw_end
            updated["deadlineTimeVerified"] = has_explicit_time(raw_end)
            updated["candidateInfoUpdateDeadlineIso"] = KPSS_2026_2_DATE_EVIDENCE["candidateInfoUpdateDeadlineIso"]
            updated["applicationChannel"] = updated.get("applicationChannel") or "ÖSYM AİS (ais.osym.gov.tr)"
            updated["applicationInstructions"] = (
                updated.get("applicationInstructions")
                or "Tercihler 17-24 Aralık 2026 tarihleri arasında (24 Aralık 2026 saat 23.59'a kadar) ÖSYM AİS (ais.osym.gov.tr) üzerinden gönderilir."
            )
            updated["lastVerifiedIso"] = verified_pdf_ts
            updated["officialDateEvidence"] = dict(KPSS_2026_2_DATE_EVIDENCE)
            updated["officialEvidence"] = {
                "officialAnnouncementUrl": updated.get("officialAnnouncementUrl") or updated.get("officialUrl") or KPSS_2026_2_DATE_EVIDENCE["sourcePdfUrl"],
                "guidePdfUrl": KPSS_2026_2_DATE_EVIDENCE["sourcePdfUrl"],
                "archivedPdfSha256": KPSS_2026_2_DATE_EVIDENCE["archivedPdfSha256"],
                "applicationDates": {
                    "start": raw_start,
                    "end": raw_end,
                    "deadlineTimeVerified": has_explicit_time(raw_end),
                    "candidateInfoUpdateDeadline": KPSS_2026_2_DATE_EVIDENCE["candidateInfoUpdateDeadlineIso"],
                    "timezone": "Europe/Istanbul",
                },
                "applicationInstructions": updated["applicationInstructions"],
                "kpssRuleType": "CENTRAL_PLACEMENT_KPSS_REQUIRED",
                "verificationTimestampIso": verified_pdf_ts,
            }
            updated["lifecycleState"] = (
                "ACTIVE" if cls["campaignState"] == "APPLICATION_OPEN"
                else ("UPCOMING" if cls["campaignState"] == "UPCOMING" else ("CLOSED" if cls["campaignState"] == "APPLICATION_CLOSED" else "DATE_UNKNOWN"))
            )
            updated["status"] = updated["lifecycleState"]

        # Mevcut gerçek doğrulama zamanını yalnızca varsa eşitle (asla now_iso uydurma!)
        genuine_ts = extract_genuine_verified_timestamp(updated)
        if genuine_ts:
            if not is_valid_iso_timestamp(updated.get("lastVerifiedIso")):
                updated["lastVerifiedIso"] = genuine_ts
            if isinstance(updated.get("officialEvidence"), dict) and updated["officialEvidence"]:
                ev_copy = dict(updated["officialEvidence"])
                if not is_valid_iso_timestamp(ev_copy.get("verificationTimestampIso")):
                    ev_copy["verificationTimestampIso"] = genuine_ts
                updated["officialEvidence"] = ev_copy

        # Bilinmeyen bitiş saati ASLA doğrulanmış kesin saat gibi sunulmaz
        eff_deadline = updated.get("applicationDeadlineIso") or updated.get("applicationEnd")
        if updated.get("deadlineTimeVerified") and not has_explicit_time(str(eff_deadline or "")):
            updated["deadlineTimeVerified"] = False
        if isinstance(updated.get("officialEvidence"), dict) and isinstance(updated["officialEvidence"].get("applicationDates"), dict):
            app_dates = dict(updated["officialEvidence"]["applicationDates"])
            app_end_ev = app_dates.get("end") or eff_deadline
            if app_dates.get("deadlineTimeVerified") and not has_explicit_time(str(app_end_ev or "")):
                app_dates["deadlineTimeVerified"] = False
                ev_copy = dict(updated["officialEvidence"])
                ev_copy["applicationDates"] = app_dates
                updated["officialEvidence"] = ev_copy

        # Follow-up olaylar asla yeni kota sayılmaz
        if cls["isFollowUpEvent"]:
            updated["totalQuota"] = 0
        # Tarihi bilinmeyen ama "ACTIVE" kalmış eski kayıtları güvenli hale getir (asla sabit ACTIVE/OPEN bırakma!)
        if cls["campaignState"] == "REVIEW_REQUIRED" and updated.get("lifecycleState") == "ACTIVE":
            updated["lifecycleState"] = "DATE_UNKNOWN"
            updated["status"] = "DATE_UNKNOWN"
        elif cls["campaignState"] == "APPLICATION_CLOSED" and updated.get("lifecycleState") == "ACTIVE":
            updated["lifecycleState"] = "CLOSED"
            updated["status"] = "CLOSED"
        kept_anns.append(updated)

    if include_verified_campaigns:
        verified_anns, verified_pos = _verified_stage541_campaigns(now_iso=now_iso)
        kept_anns.extend(verified_anns)
    else:
        verified_pos = []

    ann_by_id = {str(a["id"]): a for a in kept_anns}
    kept_pos: list[dict[str, Any]] = []
    removed_pos_count = 0
    removed_pos_reasons: dict[str, int] = {}

    for raw_p in orig_pos:
        aid = str(raw_p.get("announcementId", ""))
        if aid in replaced_ann_ids:
            removed_pos_count += 1
            removed_pos_reasons["replacedByLiveVerifiedCampaign"] = removed_pos_reasons.get("replacedByLiveVerifiedCampaign", 0) + 1
            continue
        if aid in removed_ann_ids:
            removed_pos_count += 1
            removed_pos_reasons["parentAnnouncementRemovedInvalid"] = removed_pos_reasons.get("parentAnnouncementRemovedInvalid", 0) + 1
            continue
        parent = ann_by_id.get(aid)
        if (
            parent
            and parent.get("announcementEvent") in FOLLOW_UP_EVENTS
            and not parent.get("isCancelled")
            and parent.get("campaignState") != "CANCELLED"
        ):
            removed_pos_count += 1
            removed_pos_reasons["parentIsFollowUpEvent"] = removed_pos_reasons.get("parentIsFollowUpEvent", 0) + 1
            continue
        p = dict(raw_p)
        cls_p = classify_record(
            title=str(p.get("title") or p.get("positionTitle") or ""),
            institution=str(p.get("institution") or (parent or {}).get("officialInstitution", "")),
            source_id=str((parent or {}).get("sourceId", "")),
            occupation=str(p.get("title") or p.get("positionTitle") or ""),
            body_snippet=" ".join(str(x) for x in p.get("specialConditions", [])),
            app_start=(parent or {}).get("applicationStartDateIso") or (parent or {}).get("applicationStart"),
            app_end=(parent or {}).get("applicationDeadlineIso") or (parent or {}).get("applicationEnd"),
            now_iso=now_iso,
        )
        p["employmentType"] = p.get("employmentType") or cls_p["employmentType"]
        p["recruitmentMethod"] = p.get("recruitmentMethod") or cls_p["recruitmentMethod"]
        p.setdefault("campaignId", (parent or {}).get("campaignId") or aid)
        # KPSS belirsizse asla otomatik KPSS_FREE veya düşük puan varsayma
        if p.get("kpssStatus") is None:
            if p.get("kpssType") or p.get("requiredKpssScoreTypes"):
                p["kpssStatus"] = "KPSS_REQUIRED"
            elif any("kpss şartı aranm" in tr_lower(str(s)) for s in p.get("specialConditions", [])):
                p["kpssStatus"] = "KPSS_FREE_VERIFIED"
            else:
                p["kpssStatus"] = "UNKNOWN"
        kept_pos.append(p)

    kept_pos.extend(verified_pos)

    # Küresel kaynak-isim-alanları arası kanonik kampanya tekilleştirmesi (tüm kurumlar!)
    existing_aliases = dict(snap_data.get("campaignIdAliases") or {})
    deduped_anns, deduped_pos, new_alias_map, merge_events, dedup_pos_audit = deduplicate_campaigns_globally(
        kept_anns,
        kept_pos,
    )
    combined_aliases = dict(existing_aliases)
    combined_aliases.update(new_alias_map)

    # Bağlama öncesi referans bütünlüğü geçişi: karantinaya alınan alım dışı ebeveynlerin
    # bağımlı takip kayıtları yanlışlıkla başka bir aktif kampanyaya bağlanmadan önce çözülür.
    known_removed_records = [*removed_invalid, *(prior_removed_records or [])]
    deduped_anns, deduped_pos, combined_aliases, pre_integrity_audit = enforce_referential_integrity(
        deduped_anns,
        deduped_pos,
        removed_records=known_removed_records,
        alias_map=combined_aliases,
        tombstones=tombstones,
    )
    for dep_removed in pre_integrity_audit["quarantinedDependentEvents"]:
        dep_id = str(dep_removed["id"])
        removed_ann_ids.add(dep_id)
        removed_invalid.append(dep_removed)

    follow_up_link_stats = link_follow_up_events(deduped_anns)
    event_identity_stats = detect_event_identity_conflicts(deduped_anns)

    # Nihai evrensel referans bütünlüğü geçişi (tüm sınıflandırma, karantina, tekilleştirme,
    # takip bağlama, kimlik çakışması tespiti ve alias çözümlemesi sonrası!)
    known_removed_records = [*removed_invalid, *(prior_removed_records or [])]
    deduped_anns, deduped_pos, combined_aliases, post_integrity_audit = enforce_referential_integrity(
        deduped_anns,
        deduped_pos,
        removed_records=known_removed_records,
        alias_map=combined_aliases,
        tombstones=tombstones,
    )
    for dep_removed in post_integrity_audit["quarantinedDependentEvents"]:
        dep_id = str(dep_removed["id"])
        removed_ann_ids.add(dep_id)
        removed_invalid.append(dep_removed)
    if post_integrity_audit["quarantinedDependentEvents"]:
        event_identity_stats = detect_event_identity_conflicts(deduped_anns)

    combined_quarantined_deps = [
        *pre_integrity_audit["quarantinedDependentEvents"],
        *post_integrity_audit["quarantinedDependentEvents"],
    ]
    combined_unlinked_orphans = [
        *pre_integrity_audit["unlinkedOrphanedFollowUps"],
        *post_integrity_audit["unlinkedOrphanedFollowUps"],
    ]
    integrity_audit = {
        "orphanReferencesBefore": pre_integrity_audit["orphanReferencesBefore"],
        "orphanReferencesAfter": post_integrity_audit["orphanReferencesAfter"],
        "orphanBreakdownBefore": pre_integrity_audit["orphanBreakdownBefore"],
        "orphanBreakdownAfter": post_integrity_audit["orphanBreakdownAfter"],
        "quarantinedDependentEventsCount": len(combined_quarantined_deps),
        "quarantinedDependentEvents": combined_quarantined_deps,
        "unlinkedOrphanedFollowUpsCount": len(combined_unlinked_orphans),
        "unlinkedOrphanedFollowUps": combined_unlinked_orphans,
        "aliasedParentReferencesResolvedCount": (
            int(pre_integrity_audit["aliasedParentReferencesResolvedCount"])
            + int(post_integrity_audit["aliasedParentReferencesResolvedCount"])
        ),
        "circularReferencesBrokenCount": (
            int(pre_integrity_audit["circularReferencesBrokenCount"])
            + int(post_integrity_audit["circularReferencesBrokenCount"])
        ),
        "danglingAliasesRemovedCount": (
            int(pre_integrity_audit["danglingAliasesRemovedCount"])
            + int(post_integrity_audit["danglingAliasesRemovedCount"])
        ),
        "droppedOrphanPositionsCount": (
            int(pre_integrity_audit["droppedOrphanPositionsCount"])
            + int(post_integrity_audit["droppedOrphanPositionsCount"])
        ),
    }

    # Her duyuru için nihai Stage 5.4.3 evrensel kategori ve triyaj kovasını yeniden hesapla
    for ann in deduped_anns:
        if is_sbb_listing(ann):
            enforce_sbb_review(ann, now_iso)
            continue
        if is_stage58_listing(ann):
            enforce_listing_review(ann, now_iso)
            continue
        cls_final = classify_record(
            title=str(ann.get("title", "")),
            institution=str(ann.get("officialInstitution", "")),
            source_id=str(ann.get("sourceId", "")),
            body_snippet=str(ann.get("summary", "")),
            app_start=ann.get("applicationStartDateIso") or ann.get("applicationStart"),
            app_end=ann.get("applicationDeadlineIso") or ann.get("applicationEnd"),
            now_iso=now_iso,
            explicit_campaign_state=ann.get("campaignState"),
            url=str(ann.get("officialAnnouncementUrl") or ann.get("officialUrl") or ""),
            application_instructions=str(ann.get("applicationInstructions") or ann.get("applicationChannel") or ""),
            quota=int(ann["totalQuota"]) if ann.get("totalQuota") is not None else None,
            parent_announcement_id=ann.get("parentAnnouncementId") or ann.get("linkedRecruitmentId"),
        )
        ann["universalCategory"] = cls_final["universalCategory"]
        ann["classificationEvidence"] = cls_final["classificationEvidence"]
        ann["classificationRulesVersion"] = CLASSIFICATION_RULES_VERSION
        triage_disp, triage_reason = classify_triage_disposition(ann, now_iso=now_iso)
        ann["triageDisposition"] = triage_disp
        ann["quarantineReason"] = triage_reason if triage_disp.startswith(("QUARANTINE_", "REVIEW_")) else None

    # Deterministik sıralama (idempotent SHA-256 için)
    deduped_anns.sort(key=lambda a: str(a.get("id", "")))
    deduped_pos.sort(key=lambda p: str(p.get("id", "")))

    # Mevcut ve yeni eklenen pozisyonların açık denetimi
    orig_pos_ids = {str(p.get("id", "")) for p in orig_pos}
    final_pos_ids = {str(p.get("id", "")) for p in deduped_pos}
    osym_positions_count = sum(1 for p in deduped_pos if str(p.get("announcementId") or "") == "osym_kpss_2026_2")

    position_audit = {
        "inputPositions": len(orig_pos),
        "outputPositions": len(deduped_pos),
        "addedPositionsCount": len(final_pos_ids - orig_pos_ids),
        "removedPositionsCount": len(orig_pos_ids - final_pos_ids),
        "removedPositionsBreakdown": removed_pos_reasons,
        "remappedAnnouncementIdCount": dedup_pos_audit["remappedAnnouncementIdCount"],
        "deduplicatedDuplicatePositionsCount": dedup_pos_audit["deduplicatedDuplicatePositionsCount"],
        "droppedOrphanPositionsCount": dedup_pos_audit["droppedOrphanPositionsCount"],
        "osymKpss20262PositionsCount": osym_positions_count,
    }

    reconciled = dict(snap_data)
    reconciled["snapshotVersion"] = max(int(snap_data.get("snapshotVersion", 1)) + 1, 4)
    reconciled["generatedAtIso"] = now_iso
    reconciled["reconciliationStage"] = "5.4.3"
    reconciled["classificationRulesVersion"] = CLASSIFICATION_RULES_VERSION
    reconciled["announcements"] = deduped_anns
    reconciled["positions"] = deduped_pos
    reconciled["campaignIdAliases"] = dict(sorted(combined_aliases.items()))
    reconciled["reconciliationAudit"] = {
        "removedInvalidIds": sorted(removed_ann_ids),
        "mergedDuplicateCampaigns": merge_events,
        "followUpLinkStats": follow_up_link_stats,
        "eventIdentityStats": event_identity_stats,
        "identityConflictCount": event_identity_stats["identityConflictRecordsCount"],
        "referentialIntegrityAudit": integrity_audit,
        "positionAudit": position_audit,
    }

    state_counts: dict[str, int] = {}
    emp_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    category_counts: dict[str, int] = {}
    triage_counts: dict[str, int] = {}
    unresolved_items: list[dict[str, Any]] = []
    unresolved_bucket_counts: dict[str, int] = {}
    active_opportunity_evidence: list[dict[str, Any]] = []
    active_gate_failures: list[dict[str, Any]] = []
    review_queue: dict[str, list[dict[str, Any]]] = {
        "potentialGenuineRecruitment": [],
        "unlinkedFollowUp": [],
        "identityConflicts": [],
    }
    quarantine_buckets: dict[str, list[dict[str, Any]]] = {
        "generalInfoPages": [],
        "confirmedIrrelevant": [],
    }

    for r_inv in removed_invalid:
        if r_inv.get("reason") == "GENERAL_INFORMATION" or r_inv.get("triageDisposition") == "QUARANTINE_GENERAL_INFO":
            quarantine_buckets["generalInfoPages"].append(r_inv)
        else:
            quarantine_buckets["confirmedIrrelevant"].append(r_inv)

    for a in deduped_anns:
        cs = str(a.get("campaignState", "REVIEW_REQUIRED"))
        et = str(a.get("employmentType", "UNKNOWN"))
        ev = str(a.get("announcementEvent", "UNKNOWN"))
        uc = str(a.get("universalCategory", "UNRESOLVED_ANNOUNCEMENT"))
        td = str(a.get("triageDisposition", "REVIEW_POTENTIAL_RECRUITMENT"))
        state_counts[cs] = state_counts.get(cs, 0) + 1
        emp_counts[et] = emp_counts.get(et, 0) + 1
        event_counts[ev] = event_counts.get(ev, 0) + 1
        category_counts[uc] = category_counts.get(uc, 0) + 1
        triage_counts[td] = triage_counts.get(td, 0) + 1
        url_val = str(a.get("officialAnnouncementUrl") or a.get("officialUrl") or "")

        if td == "REVIEW_POTENTIAL_RECRUITMENT":
            review_queue["potentialGenuineRecruitment"].append({
                "id": a.get("id"),
                "institution": a.get("officialInstitution"),
                "title": a.get("title"),
                "universalCategory": uc,
                "reason": a.get("quarantineReason"),
                "officialUrl": url_val,
            })
        elif td == "REVIEW_UNLINKED_FOLLOW_UP":
            review_queue["unlinkedFollowUp"].append({
                "id": a.get("id"),
                "institution": a.get("officialInstitution"),
                "title": a.get("title"),
                "announcementEvent": ev,
                "universalCategory": uc,
                "originalParentAnnouncementId": a.get("originalParentAnnouncementId"),
                "parentReferenceStatus": a.get("parentReferenceStatus"),
                "reason": a.get("quarantineReason"),
                "officialUrl": url_val,
            })
        elif td == "REVIEW_EVENT_IDENTITY_CONFLICT":
            review_queue["identityConflicts"].append({
                "id": a.get("id"),
                "institution": a.get("officialInstitution"),
                "title": a.get("title"),
                "announcementEvent": ev,
                "universalCategory": uc,
                "eventIdentityStatus": a.get("eventIdentityStatus"),
                "identityConflictPartnerIds": a.get("identityConflictPartnerIds", []),
                "reason": a.get("identityConflictReason") or a.get("quarantineReason"),
                "officialUrl": url_val,
            })

        if cs == "REVIEW_REQUIRED":
            bucket, reason = classify_unresolved_bucket(str(a.get("title") or ""), url_val, ev, et)
            unresolved_bucket_counts[bucket] = unresolved_bucket_counts.get(bucket, 0) + 1
            unresolved_items.append({
                "id": a.get("id"),
                "institution": a.get("officialInstitution"),
                "title": a.get("title"),
                "announcementEvent": ev,
                "universalCategory": uc,
                "triageDisposition": td,
                "employmentType": et,
                "categoryBucket": bucket,
                "reason": reason,
                "officialUrl": url_val,
            })
        if (
            ev == "ORIGINAL_RECRUITMENT"
            and cs == "APPLICATION_OPEN"
            and str(a.get("verificationStatus") or "").upper() != "REVIEW_REQUIRED"
        ):
            gate_res = evaluate_active_opportunity_gate(a, now_iso=now_iso)
            if not gate_res["passed"]:
                active_gate_failures.append({
                    "id": a.get("id"),
                    "failedChecks": gate_res["failedChecks"],
                })
            active_opportunity_evidence.append({
                "id": a.get("id"),
                "institution": a.get("officialInstitution"),
                "title": a.get("title"),
                "applicationStart": a.get("applicationStartDateIso") or a.get("applicationStart"),
                "applicationEnd": a.get("applicationDeadlineIso") or a.get("applicationEnd"),
                "deadlineTimeVerified": bool(a.get("deadlineTimeVerified")),
                "applicationInstructions": a.get("applicationInstructions") or a.get("applicationChannel"),
                "totalQuota": a.get("totalQuota"),
                "verificationStatus": a.get("verificationStatus"),
                "lastVerifiedIso": a.get("lastVerifiedIso"),
                "qualityGatePassed": gate_res["passed"],
                "officialEvidence": a.get("officialEvidence"),
            })

    # Kampanya bazlı benzersiz kota hesabı (çift sayım yok!)
    campaign_quotas: dict[str, int] = {}
    for a in deduped_anns:
        if a.get("parentAnnouncementId") is None and a.get("announcementEvent") == "ORIGINAL_RECRUITMENT":
            cid = str(a.get("campaignId") or a.get("id"))
            q = int(a.get("totalQuota") or 0)
            if q > campaign_quotas.get(cid, 0):
                campaign_quotas[cid] = q

    report = {
        "stage": "5.4.3",
        "classificationRulesVersion": CLASSIFICATION_RULES_VERSION,
        "reconciledAtIso": now_iso,
        "inputAnnouncementCount": len(orig_anns),
        "inputPositionCount": len(orig_pos),
        "outputAnnouncementCount": len(deduped_anns),
        "outputPositionCount": len(deduped_pos),
        "removedInvalidCount": len(removed_invalid),
        "removedInvalidRecords": removed_invalid,
        "removedPositionCount": removed_pos_count,
        "replacedByLiveVerified": sorted(set(replaced_by_verified)),
        "mergedDuplicateCampaignsCount": len(merge_events),
        "mergedDuplicateCampaigns": merge_events,
        "followUpLinkStats": follow_up_link_stats,
        "eventIdentityStats": event_identity_stats,
        "identityConflictCount": len(review_queue["identityConflicts"]),
        "referentialIntegrityAudit": integrity_audit,
        "orphanReferencesBefore": integrity_audit["orphanReferencesBefore"],
        "orphanReferencesAfter": integrity_audit["orphanReferencesAfter"],
        "campaignIdAliases": dict(sorted(combined_aliases.items())),
        "positionAudit": position_audit,
        "kpss20262DateEvidence": KPSS_2026_2_DATE_EVIDENCE,
        "activeOpportunityCount": len(active_opportunity_evidence),
        "activeOpportunityGateFailures": active_gate_failures,
        "activeOpportunityEvidence": active_opportunity_evidence,
        "upcomingCount": sum(
            1 for a in deduped_anns
            if a.get("announcementEvent") == "ORIGINAL_RECRUITMENT" and a.get("campaignState") == "UPCOMING"
        ),
        "closedCampaignCount": sum(
            1 for a in deduped_anns
            if a.get("announcementEvent") == "ORIGINAL_RECRUITMENT" and a.get("campaignState") == "APPLICATION_CLOSED"
        ),
        "followUpAnnouncementCount": sum(
            1 for a in deduped_anns if a.get("announcementEvent") in FOLLOW_UP_EVENTS
        ),
        "reviewRequiredCount": state_counts.get("REVIEW_REQUIRED", 0),
        "reviewRequiredBucketBreakdown": dict(sorted(unresolved_bucket_counts.items())),
        "reviewRequiredAudit": unresolved_items,
        "reviewQueue": review_queue,
        "quarantineBuckets": quarantine_buckets,
        "universalCategoryBreakdown": dict(sorted(category_counts.items())),
        "triageDispositionBreakdown": dict(sorted(triage_counts.items())),
        "campaignStateBreakdown": dict(sorted(state_counts.items())),
        "employmentTypeBreakdown": dict(sorted(emp_counts.items())),
        "announcementEventBreakdown": dict(sorted(event_counts.items())),
        "verifiedCampaignQuotas": {
            "saglik_2026_8939_surekli_isci": 8939,
            "egm_2026_16_surekli_isci": 16,
            "cte_2026_334_sozlesmeli": 334,
            "adalet_2026_18_muhendis": 18,
            "adalet_2026_22_bilisim": 22,
        },
        "totalUniqueCampaignQuota": sum(campaign_quotas.values()),
        "actualRun3V6ArtifactTested": False,
        "run2V5ArtifactTested": False,
        "run3V6ArtifactNote": "GitHub Actions Run #3 V6 artifact is not present in this workspace; reconciliation executed against local baseline liyakat_snapshot_v3.json.gz plus archived KPSS-2026/2 official guide PDF and live-verified official .gov.tr sources.",
    }
    return reconciled, report


def sanitize_monitor_state(
    state_path: Path,
    removed_ids: set[str],
    alias_map: dict[str, str] | None = None,
) -> int:
    """Önbelleklenen monitor_state.json içinden silinen/geçersiz/yinelenen kayıtları temizler ve tombstone saklar."""
    if not state_path.exists():
        return 0
    state = json.loads(state_path.read_text(encoding="utf-8"))
    cleaned = 0
    purge_ids = set(removed_ids) | set((alias_map or {}).keys())
    for key in ("seen_announcements", "cached_announcements"):
        bucket = state.get(key)
        if isinstance(bucket, dict):
            for rid in list(purge_ids):
                if rid in bucket:
                    del bucket[rid]
                    cleaned += 1
        elif isinstance(bucket, list):
            new_list = [x for x in bucket if (x.get("id") if isinstance(x, dict) else x) not in purge_ids]
            cleaned += len(bucket) - len(new_list)
            state[key] = new_list
    tombstones_changed = False
    if removed_ids:
        existing_tombstones = set(state.get("excluded_invalid_ids") or [])
        updated_tombstones = sorted(existing_tombstones | set(removed_ids))
        if updated_tombstones != state.get("excluded_invalid_ids"):
            state["excluded_invalid_ids"] = updated_tombstones
            tombstones_changed = True
    if alias_map:
        existing_aliases = dict(state.get("campaign_id_aliases") or {})
        existing_aliases.update(alias_map)
        cleaned_aliases = {
            k: v
            for k, v in existing_aliases.items()
            if k != v and v not in removed_ids and v not in set(state.get("excluded_invalid_ids") or [])
        }
        state["campaign_id_aliases"] = dict(sorted(cleaned_aliases.items()))
        if isinstance(state.get("canonical_dedup_index"), dict):
            excluded_all = set(state.get("excluded_invalid_ids") or []) | set(removed_ids)
            state["canonical_dedup_index"] = {
                k: cleaned_aliases.get(v, v)
                for k, v in state["canonical_dedup_index"].items()
                if v not in excluded_all and cleaned_aliases.get(v, v) not in excluded_all
            }
    elif removed_ids:
        excluded_all = set(state.get("excluded_invalid_ids") or []) | set(removed_ids)
        if isinstance(state.get("campaign_id_aliases"), dict):
            state["campaign_id_aliases"] = {
                k: v
                for k, v in state["campaign_id_aliases"].items()
                if v not in excluded_all
            }
        if isinstance(state.get("canonical_dedup_index"), dict):
            state["canonical_dedup_index"] = {
                k: v
                for k, v in state["canonical_dedup_index"].items()
                if v not in excluded_all
            }
    if cleaned > 0 or tombstones_changed or alias_map or removed_ids:
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return cleaned


def main() -> None:
    parser = argparse.ArgumentParser(description="Stage 5.4.1-final idempotent data reconciliation and migration.")
    parser.add_argument("--input", default=str(DEFAULT_INPUT))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    parser.add_argument("--state", default=str(DEFAULT_STATE))
    parser.add_argument("--now-iso", default=VERIFIED_AT_ISO)
    args = parser.parse_args()

    in_path = Path(args.input)
    out_path = Path(args.output)
    rep_path = Path(args.report)
    state_path = Path(args.state)

    with gzip.open(in_path, "rt", encoding="utf-8") as f:
        snap_data = json.load(f)

    existing_tombstones: set[str] = set()
    if state_path.exists():
        try:
            existing_tombstones = set(json.loads(state_path.read_text(encoding="utf-8")).get("excluded_invalid_ids") or [])
        except Exception:
            existing_tombstones = set()

    reconciled, report = reconcile_snapshot_data(snap_data, now_iso=args.now_iso, excluded_tombstones=existing_tombstones)
    removed_ids = {r["id"] for r in report["removedInvalidRecords"]}
    cleaned_state_entries = sanitize_monitor_state(state_path, removed_ids, alias_map=report["campaignIdAliases"])
    report["cleanedMonitorStateEntries"] = cleaned_state_entries

    raw_bytes = json.dumps(reconciled, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_suffix(".tmp")
    with open(tmp_out, "wb") as raw_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0) as gz:
            gz.write(raw_bytes)
    tmp_out.replace(out_path)

    report["outputSnapshotPath"] = str(out_path)
    report["outputSnapshotBytes"] = out_path.stat().st_size
    report["outputSnapshotSha256"] = _sha256_bytes(out_path.read_bytes())

    rep_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "ok": True,
        "output": str(out_path),
        "bytes": report["outputSnapshotBytes"],
        "sha256": report["outputSnapshotSha256"],
        "inputAnnouncements": report["inputAnnouncementCount"],
        "outputAnnouncements": report["outputAnnouncementCount"],
        "removedInvalidCount": report["removedInvalidCount"],
        "mergedDuplicateCampaignsCount": report["mergedDuplicateCampaignsCount"],
        "activeOpportunities": report["activeOpportunityCount"],
        "closedCampaigns": report["closedCampaignCount"],
        "followUpAnnouncements": report["followUpAnnouncementCount"],
        "osymKpss20262PositionsCount": report["positionAudit"]["osymKpss20262PositionsCount"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
