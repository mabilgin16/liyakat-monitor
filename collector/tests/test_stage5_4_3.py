"""Aşama 5.4.3: Evrensel Sınıflandırma, Yaşam Döngüsü, Karantina ve Kalite Kapısı Regresyon Testleri.

14 zorunlu kapsamın pozitif ve negatif testlerini içerir:
1. Kurum içi yer değiştirme / tayin kuraları (Sağlık Bakanlığı 2023, 2024, 2025 dahil)
2. Mevcut personel atama / kadroya geçiş / tebligat duyuruları
3. İlgisiz sosyal güvenlik / prim / mevzuat süre uzatımları
4. Gerçek kampanyaya bağlı başvuru/tercih süresi uzatımları
5. Genel bilgilendirme / portal sayfaları (Sahil Güvenlik dahil)
6. Yinelenen İŞKUR sınav / mülakat duyuruları
7. Kapanmış alım kampanyaları (aktif fırsat sayılmaz)
8. Gerçek yeni dış kamu alımı
9. Resmî olarak doğrulanmış KPSS'siz alım
10. Bilinmeyen uygunluk / eksik KPSS bilgisinin KPSS'siz varsayılmaması
11. Bayat önbellek kayıtlarının tombstone ile dirilmesinin engellenmesi
12. Üretim hattı mutabakatı (`reconcile_snapshot_data` + `monitor_service.py`)
13. Tekrarlı mutabakat idempotency kontrolü
14. 10.980 tarihsel yerleştirme arşivi bütünlüğü
+ 7 aşamalı aktif fırsat kalite kapısı, 4 kovalı review/quarantine ayrımı,
  31 kaynak kapsam denetimi ve Linux `fcntl` kilidi kontrolü.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

COLLECTOR_ROOT = Path(__file__).resolve().parent.parent
if str(COLLECTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_ROOT))

from collector.dedup_and_validation import (
    deduplicate_campaigns_globally,
    link_follow_up_events,
)
from collector.universal_classifier import (
    CLASSIFICATION_RULES_VERSION,
    EXCLUDED_NON_RECRUITMENT_EVENTS,
    UNIVERSAL_CATEGORIES,
    classify_record,
    classify_triage_disposition,
    evaluate_active_opportunity_gate,
)
from monitor_service import ExecutionLock, run_collection_cycle
from reconcile_stage5_4_1 import VERIFIED_AT_ISO, reconcile_snapshot_data, sanitize_monitor_state
from source_coverage_audit_stage5_4_3 import build_source_coverage_audit
from verify_artifact_stage5_4_3 import verify_artifact_stage543

EXPECTED_HISTORICAL_RECORDS = 10980
EXPECTED_HISTORICAL_SHA256 = "405f138da326c593435c0d73875c252617860f1f7261d4b5bf825de48795b803"


class Stage543UniversalClassificationTests(unittest.TestCase):
    def test_00_has_all_19_universal_categories_and_version(self) -> None:
        self.assertEqual(19, len(UNIVERSAL_CATEGORIES))
        self.assertEqual("5.4.3-v1", CLASSIFICATION_RULES_VERSION)
        for ev in ("INTERNAL_PERSONNEL_TRANSFER", "INTERNAL_APPOINTMENT", "EXISTING_EMPLOYEE_NOTICE", "UNRELATED_LEGISLATION"):
            self.assertIn(ev, EXCLUDED_NON_RECRUITMENT_EVENTS)

    # 1. Internal transfers (MoH 2023/2024/2025 relocation lotteries)
    def test_01_internal_transfers_excluded_positive_and_negative(self) -> None:
        for title in (
            "2023 Yılı İller Arası Yer Değiştirme Kurası Duyurusu",
            "2024 Yılı Haziran Dönemi İsteğe Bağlı İller Arası Yer Değişikliği Kurası",
            "2025 Yılı Kurum İçi Yer Değiştirme ve Yeniden Atama Kurası",
            "Eş Durumu Mazereti Nedeniyle Yer Değiştirme Kurası Hakkında",
            "118. Dönem Devlet Hizmet Yükümlülüğü (DHY) Kurası",
            "Sağlık Mazereti Atama Kurası Takvimi",
        ):
            res = classify_record(title=title, institution="T.C. Sağlık Bakanlığı", source_id="saglik", now_iso=VERIFIED_AT_ISO)
            self.assertEqual("INTERNAL_PERSONNEL_TRANSFER", res["announcementEvent"], title)
            self.assertEqual("INTERNAL_PERSONNEL_TRANSFER", res["universalCategory"], title)
            self.assertTrue(res["isExcludedNonRecruitment"], title)
            self.assertFalse(res["isActiveOpportunity"], title)
            self.assertEqual("QUARANTINE_IRRELEVANT", res["triageDisposition"], title)

        # Negative: genuine external permanent worker recruitment must NOT be treated as internal transfer
        ext = classify_record(
            title="Taşra Teşkilatı Hizmet Birimlerinde İstihdam Edilmek Üzere 8.939 Sürekli İşçi Alım İlanı",
            institution="T.C. Sağlık Bakanlığı",
            source_id="saglik",
            app_start="2026-12-22",
            app_end="2026-12-28",
            quota=8939,
            now_iso=VERIFIED_AT_ISO,
        )
        self.assertEqual("ORIGINAL_RECRUITMENT", ext["announcementEvent"])
        self.assertFalse(ext["isExcludedNonRecruitment"])

    # 2. Existing employee appointments and notices
    def test_02_existing_employee_appointments_and_notices_excluded(self) -> None:
        for title in (
            "663 Sayılı KHK 45/A Kapsamında Sözleşmeli Personelin Kadroya Geçirilmesi Duyurusu",
            "Mevcut Personelin Kadroya Geçiş İşlemleri Hakkında",
            "Asaleten Atanma İşlemleri Tamamlanan Personel",
        ):
            res = classify_record(title=title, institution="T.C. Sağlık Bakanlığı", source_id="saglik", now_iso=VERIFIED_AT_ISO)
            self.assertEqual("INTERNAL_APPOINTMENT", res["announcementEvent"], title)
            self.assertTrue(res["isExcludedNonRecruitment"], title)
            self.assertFalse(res["isActiveOpportunity"], title)

        for title in (
            "4/B Sözleşmeli Personel Tebligat ve Görevden Ayrılma Duyurusu",
            "Sağlık Personeli Atama İptali ve İstifa Eden Personel İşlemleri",
            "Geçici Görevlendirme ve Vekalet Görevlendirme Duyurusu",
            "Döner Sermaye Ek Ödeme ve Nöbet Çizelgesi Düzenlemesi",
        ):
            res = classify_record(title=title, institution="T.C. Sağlık Bakanlığı", source_id="saglik", now_iso=VERIFIED_AT_ISO)
            self.assertEqual("EXISTING_EMPLOYEE_NOTICE", res["announcementEvent"], title)
            self.assertTrue(res["isExcludedNonRecruitment"], title)
            self.assertFalse(res["isActiveOpportunity"], title)

    # 3. Unrelated legislation falsely flagged as deadline extension
    def test_03_unrelated_legislation_never_deadline_extension(self) -> None:
        for title, body in (
            ("Sosyal Sigortalar Prim Ödeme ve Bildirge Verme Süresi Uzatıldı", "5510 sayılı kanun kapsamında prim ödeme süresi 31.12.2026 tarihine kadar uzatılmıştır."),
            ("7440 Sayılı Kanun Borç Yapılandırma Başvuru Süresinin Uzatılması", "SGK genelge uyarınca yapılandırma başvuru süresi uzatıldı."),
            ("Genel Sağlık Sigortası (GSS) Gelir Testi ve Prim Teşvik Tebliğinde Değişiklik", "Mevzuat değişikliği duyurusu."),
            ("Vergi Beyanname Verme Süresi Uzatımı Hakkında Duyuru", "İdari para cezası ve beyanname düzenlemesi."),
        ):
            res = classify_record(title=title, institution="Sosyal Güvenlik Kurumu", source_id="sgk", body_snippet=body, now_iso=VERIFIED_AT_ISO)
            self.assertEqual("UNRELATED_LEGISLATION", res["announcementEvent"], title)
            self.assertEqual("UNRELATED_LEGISLATION", res["universalCategory"], title)
            self.assertTrue(res["isExcludedNonRecruitment"], title)
            self.assertNotEqual("DEADLINE_EXTENSION", res["announcementEvent"], title)

    # 4. Genuine campaign deadline extension
    def test_04_genuine_deadline_extension_classified_and_linked(self) -> None:
        res = classify_record(
            title="334 Sözleşmeli Personel Alımı Tercih Süresinin Uzatılmasına İlişkin Duyuru",
            institution="Ceza ve Tevkifevleri Genel Müdürlüğü",
            source_id="cte",
            parent_announcement_id="cte_2026_334_sozlesmeli",
            previous_deadline="2026-10-31T23:59:00+03:00",
            app_end="2026-11-06T23:59:00+03:00",
            now_iso=VERIFIED_AT_ISO,
        )
        self.assertEqual("DEADLINE_EXTENSION", res["announcementEvent"])
        self.assertEqual("APPLICATION_DEADLINE_EXTENSION", res["universalCategory"])
        self.assertTrue(res["isFollowUpEvent"])
        self.assertFalse(res["isActiveOpportunity"])
        self.assertTrue(res["classificationEvidence"]["deadlineChanged"])
        self.assertEqual("LINKED_FOLLOW_UP", res["triageDisposition"])

        # Unlinked deadline extension must be queued honestly, never guessed
        unlinked = classify_record(
            title="Sözleşmeli Personel Alımı Başvuru Süresi Uzatıldı",
            institution="T.C. Adalet Bakanlığı",
            source_id="adalet",
            now_iso=VERIFIED_AT_ISO,
        )
        self.assertEqual("DEADLINE_EXTENSION", unlinked["announcementEvent"])
        self.assertEqual("REVIEW_UNLINKED_FOLLOW_UP", unlinked["triageDisposition"])

    # 5. General info pages (Coast Guard etc.)
    def test_05_coast_guard_and_portal_info_pages_quarantined(self) -> None:
        for title, url in (
            ("Sahil Güvenlik Komutanlığı Personel Temini", "https://www.sg.gov.tr/personel-temini"),
            ("Uzman Erbaş Temin Şartları ve Koşulları", "https://www.sg.gov.tr/temin-sartlari"),
            ("Genel Başvuru Koşulları ve Boy-Kilo Tablosu", "https://www.sg.gov.tr/genel-bilgiler"),
            ("Aday Bilgilendirme Sayfası — Ön Sağlık Muayenesi Bilgileri", "https://www.sg.gov.tr/aday-bilgilendirme"),
        ):
            res = classify_record(title=title, institution="Sahil Güvenlik Komutanlığı", source_id="sg", url=url, now_iso=VERIFIED_AT_ISO)
            self.assertEqual("GENERAL_INFORMATION", res["announcementEvent"], title)
            self.assertEqual("GENERAL_INSTITUTIONAL_INFO", res["universalCategory"], title)
            self.assertEqual("QUARANTINE_GENERAL_INFO", res["triageDisposition"], title)
            self.assertTrue(res["isExcludedNonRecruitment"], title)

    # 6. Duplicate İŞKUR exam announcements deduplicated
    def test_06_duplicate_iskur_exam_announcements_deduplicated(self) -> None:
        anns = [
            {
                "id": "iskur_exam_1",
                "sourceId": "iskur",
                "institutionId": "iskur",
                "officialInstitution": "İŞKUR",
                "title": "Sözlü Sınav Tarihleri Duyurusu (2026)",
                "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                "publicationDate": "2026-12-10",
                "officialUrl": "https://www.iskur.gov.tr/duyurular/sozlu-sinav-2026?utm_source=web",
            },
            {
                "id": "iskur_kurum_disi_exam_2",
                "sourceId": "iskur_kurum_disi",
                "institutionId": "iskur",
                "officialInstitution": "İŞKUR",
                "title": "Sözlü  Sınav Tarihleri Duyurusu - 2026",
                "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                "publicationDate": "2026-12-10",
                "officialUrl": "https://www.iskur.gov.tr/duyurular/sozlu-sinav-2026?fbclid=xyz",
            },
        ]
        deduped, _, aliases, _, _ = deduplicate_campaigns_globally(anns, [])
        self.assertEqual(1, len(deduped))
        self.assertEqual(1, len(aliases))
        self.assertEqual(2, len(set(deduped[0]["sourceIds"])))

    # 7. Closed campaign never becomes active opportunity
    def test_07_closed_campaign_not_active_opportunity(self) -> None:
        res = classify_record(
            title="16 Sürekli İşçi Alımı",
            institution="Emniyet Genel Müdürlüğü",
            source_id="egm",
            app_start="2026-11-23",
            app_end="2026-11-27",
            quota=16,
            now_iso=VERIFIED_AT_ISO,
        )
        self.assertEqual("ORIGINAL_RECRUITMENT", res["announcementEvent"])
        self.assertEqual("PUBLIC_PERMANENT_WORKER", res["employmentType"])
        self.assertEqual("APPLICATION_CLOSED", res["campaignState"])
        self.assertEqual("CLOSED_APPLICATION", res["universalCategory"])
        self.assertFalse(res["isActiveOpportunity"])
        self.assertEqual("VERIFIED_CLOSED_ARCHIVE", res["triageDisposition"])

    # 8. Genuine new public recruitment passes 7-check gate
    def test_08_genuine_active_recruitment_passes_7_check_gate(self) -> None:
        ann = {
            "id": "adalet_2026_18_muhendis",
            "campaignId": "adalet_2026_18_muhendis",
            "institutionId": "adalet",
            "officialInstitution": "T.C. Adalet Bakanlığı",
            "title": "2026 Yılı Sözleşmeli Mühendis Alımı İlanı (18 Pozisyon)",
            "officialAnnouncementUrl": "https://pgm.adalet.gov.tr/Home/SayfaDetay/2026-muhendis",
            "applicationStartDateIso": "2026-12-15T00:00:00+03:00",
            "applicationDeadlineIso": "2026-12-29T23:59:59+03:00",
            "deadlineTimeVerified": True,
            "applicationInstructions": "Başvurular Kariyer Kapısı üzerinden e-Devlet ile yapılır.",
            "announcementEvent": "ORIGINAL_RECRUITMENT",
            "campaignState": "APPLICATION_OPEN",
            "verificationStatus": "OFFICIAL_PDF_VERIFIED",
            "lastVerifiedIso": VERIFIED_AT_ISO,
            "totalQuota": 18,
            "officialEvidence": {
                "officialAnnouncementUrl": "https://pgm.adalet.gov.tr/Home/SayfaDetay/2026-muhendis",
                "verificationTimestampIso": VERIFIED_AT_ISO,
                "quotaEvidence": {"totalQuota": 18},
            },
        }
        gate = evaluate_active_opportunity_gate(ann, now_iso=VERIFIED_AT_ISO)
        self.assertTrue(gate["passed"], gate["failedChecks"])
        self.assertTrue(all(gate["checks"].values()))

        # Missing application instructions MUST fail the gate
        ann_no_instr = dict(ann)
        ann_no_instr["applicationInstructions"] = ""
        ann_no_instr.pop("applicationChannel", None)
        gate_fail = evaluate_active_opportunity_gate(ann_no_instr, now_iso=VERIFIED_AT_ISO)
        self.assertFalse(gate_fail["passed"])
        self.assertIn("applicationInstructions", gate_fail["failedChecks"])

    # 9 & 10. Verified KPSS-free vs unknown eligibility (never infer KPSS-free from missing KPSS!)
    def test_09_10_kpss_free_verified_vs_unknown_not_inferred(self) -> None:
        snap = {
            "snapshotVersion": 6,
            "announcements": [
                {
                    "id": "custom_unknown_rec",
                    "sourceId": "iskur",
                    "officialInstitution": "İŞKUR",
                    "title": "10 Sürekli İşçi Alımı İlanı",
                    "officialUrl": "https://www.iskur.gov.tr/ilan/10-isci-2026",
                    "applicationStart": "2026-12-20",
                    "applicationEnd": "2026-12-28",
                    "totalQuota": 10,
                }
            ],
            "positions": [
                {
                    "id": "custom_unknown_pos",
                    "announcementId": "custom_unknown_rec",
                    "institution": "İŞKUR",
                    "title": "Sürekli İşçi",
                    "quota": 10,
                    "specialConditions": [],
                }
            ],
        }
        reconciled, _ = reconcile_snapshot_data(snap, now_iso=VERIFIED_AT_ISO)
        pos_map = {p["id"]: p for p in reconciled["positions"]}
        # Verified KPSS-free (Sağlık 8.939 official PDF)
        self.assertEqual("KPSS_FREE_VERIFIED", pos_map["saglik_2026_8939_temizlik"]["kpssStatus"])
        # Unknown eligibility MUST stay UNKNOWN, never KPSS_FREE_VERIFIED
        self.assertEqual("UNKNOWN", pos_map["custom_unknown_pos"]["kpssStatus"])

    # 11. Stale cache resurrection blocked by tombstones
    def test_11_stale_cache_resurrection_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st_path = Path(td) / "monitor_state.json"
            st_path.write_text(json.dumps({"seen_announcements": {"old_dhy_1": {}}, "excluded_invalid_ids": []}), encoding="utf-8")
            sanitize_monitor_state(st_path, {"old_dhy_1"})
            state = json.loads(st_path.read_text(encoding="utf-8"))
            self.assertIn("old_dhy_1", state["excluded_invalid_ids"])

            snap = {
                "snapshotVersion": 6,
                "announcements": [
                    {
                        "id": "old_dhy_1",
                        "sourceId": "saglik",
                        "officialInstitution": "T.C. Sağlık Bakanlığı",
                        "title": "2026 Yılı 50 Sözleşmeli Personel Alımı",
                        "officialUrl": "https://yhgm.saglik.gov.tr/old_dhy_1",
                    }
                ],
                "positions": [],
            }
            reconciled, rep = reconcile_snapshot_data(
                snap,
                now_iso=VERIFIED_AT_ISO,
                excluded_tombstones=set(state["excluded_invalid_ids"]),
                include_verified_campaigns=False,
            )
            self.assertEqual([], reconciled["announcements"])
            self.assertEqual(1, rep["removedInvalidCount"])
            self.assertEqual("TOMBSTONED_STALE_RECORD", rep["removedInvalidRecords"][0]["reason"])

    # 12 & 13. Production pipeline reconciliation + repeated reconciliation idempotency
    def test_12_13_reconciliation_and_idempotency_and_pipeline_integration(self) -> None:
        raw_snap = {
            "snapshotVersion": 6,
            "announcements": [
                {
                    "id": "moh_reloc_2025",
                    "sourceId": "saglik",
                    "officialInstitution": "T.C. Sağlık Bakanlığı",
                    "title": "2025 Yılı İller Arası Yer Değiştirme Kurası",
                    "officialUrl": "https://yhgm.saglik.gov.tr/reloc-2025",
                },
                {
                    "id": "sgk_leg_ext_1",
                    "sourceId": "sgk",
                    "officialInstitution": "Sosyal Güvenlik Kurumu",
                    "title": "Prim Ödeme Süresi Uzatıldı",
                    "officialUrl": "https://www.sgk.gov.tr/prim-uzatma",
                },
                {
                    "id": "sg_info_1",
                    "sourceId": "sg",
                    "officialInstitution": "Sahil Güvenlik Komutanlığı",
                    "title": "Uzman Erbaş Temin Şartları ve Koşulları",
                    "officialUrl": "https://www.sg.gov.tr/temin-sartlari",
                },
                {
                    "id": "unlinked_exam_1",
                    "sourceId": "yok",
                    "officialInstitution": "Yükseköğretim Kurulu (YÖK)",
                    "title": "Sözlü Sınav Tarihleri Duyurusu",
                    "officialUrl": "https://www.yok.gov.tr/duyuru/sozlu-sinav-2026",
                },
            ],
            "positions": [],
        }
        r1, rep1 = reconcile_snapshot_data(raw_snap, now_iso=VERIFIED_AT_ISO, include_verified_campaigns=True)
        r2, rep2 = reconcile_snapshot_data(r1, now_iso=VERIFIED_AT_ISO, include_verified_campaigns=True)

        # Excluded records cleanly separated into quarantine buckets
        self.assertEqual(1, len(rep1["quarantineBuckets"]["generalInfoPages"]))
        self.assertEqual(2, len(rep1["quarantineBuckets"]["confirmedIrrelevant"]))
        self.assertEqual(1, len(rep1["reviewQueue"]["unlinkedFollowUp"]))
        self.assertEqual(0, len(rep1["activeOpportunityGateFailures"]))

        # Idempotency check
        d1 = hashlib.sha256(json.dumps(r1["announcements"], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        d2 = hashlib.sha256(json.dumps(r2["announcements"], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(d1, d2)
        self.assertEqual(len(r1["announcements"]), len(r2["announcements"]))
        self.assertEqual(len(r1["positions"]), len(r2["positions"]))
        self.assertEqual(0, rep2["removedInvalidCount"])

        # Pipeline integration test with mocked fetch/adapter
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            sched_path = tdp / "schedule.json"
            sched_path.write_text(json.dumps({"sources": [{"id": "saglik", "endpoint": "https://yhgm.saglik.gov.tr/", "target_interval_minutes": 60}]}), encoding="utf-8")
            base_gz = tdp / "base.json.gz"
            with gzip.open(base_gz, "wt", encoding="utf-8") as gz:
                json.dump(raw_snap, gz, ensure_ascii=False)
            out_gz = tdp / "out.json.gz"
            state_p = tdp / "state.json"
            lock_p = tdp / "run.lock"
            sum_p = tdp / "summary.json"

            class _FakeOutcome:
                status_code = 200
                not_modified = False
                body = b"<html>ok</html>"
                sha256 = "abc123"
                etag = None
                last_modified = None
                error_message = None
                health_status = "VERIFIED_PUBLIC_SOURCE"

            with patch("monitor_service.fetch_conditional", return_value=_FakeOutcome()):
                summary = run_collection_cycle(
                    schedule_path=sched_path,
                    state_path=state_p,
                    baseline_snapshot_gz=base_gz,
                    output_snapshot_gz=out_gz,
                    lock_path=lock_p,
                    summary_path=sum_p,
                    adapter_runner=lambda *a, **k: {
                        "accessibility_status": "VERIFIED_PUBLIC_SOURCE",
                        "position_import_capability": "LISTING_DISCOVERY_ONLY",
                        "announcements": [
                            {
                                "id": "live_moh_reloc_2025",
                                "source_id": "saglik",
                                "official_institution": "T.C. Sağlık Bakanlığı",
                                "title": "2025 Yılı İller Arası Yer Değiştirme Kurası",
                                "official_announcement_url": "https://yhgm.saglik.gov.tr/reloc-2025-live",
                            }
                        ],
                        "positions": [],
                    },
                    force=True,
                    polite_delay_s=0.0,
                    reconcile_include_verified=True,
                )
            self.assertEqual("5.4.3", summary["reconciliation_summary"]["stage"])
            saved_state = json.loads(state_p.read_text(encoding="utf-8"))
            self.assertIn("live_moh_reloc_2025", saved_state["excluded_invalid_ids"])
            self.assertIn("moh_reloc_2025", saved_state["excluded_invalid_ids"])

    # 14. Historical 10,980 archive integrity preserved
    def test_14_historical_archive_10980_integrity(self) -> None:
        hist_path = COLLECTOR_ROOT / "data" / "liyakat_historical_v5.json.gzbin"
        if not hist_path.exists():
            self.skipTest("liyakat_historical_v5.json.gzbin not present in package")
        raw = hist_path.read_bytes()
        self.assertEqual(EXPECTED_HISTORICAL_SHA256, hashlib.sha256(raw).hexdigest())
        with gzip.open(hist_path, "rt", encoding="utf-8") as gz:
            data = json.load(gz)
        records = data.get("records") or data.get("results") or []
        self.assertEqual(EXPECTED_HISTORICAL_RECORDS, len(records))

    def test_15_deterministic_follow_up_linker(self) -> None:
        anns = [
            {
                "id": "egm_2026_16_worker",
                "institutionId": "egm",
                "officialInstitution": "Emniyet Genel Müdürlüğü",
                "title": "16 Sürekli İşçi Alımı",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "totalQuota": 16,
            },
            {
                "id": "egm_2026_16_lottery",
                "institutionId": "egm",
                "officialInstitution": "Emniyet Genel Müdürlüğü",
                "title": "16 Sürekli İşçi Alımı Noter Kurası Hakkında",
                "announcementEvent": "LOTTERY_ANNOUNCEMENT",
                "parentAnnouncementId": None,
            },
            {
                "id": "unlinked_other",
                "institutionId": "yok",
                "officialInstitution": "YÖK",
                "title": "Sözlü Sınav Takvimi",
                "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                "parentAnnouncementId": None,
            },
        ]
        stats = link_follow_up_events(anns)
        self.assertEqual(1, stats["linkedDeterministically"])
        self.assertEqual(1, stats["unlinkedFollowUp"])
        self.assertEqual("egm_2026_16_worker", anns[1]["parentAnnouncementId"])
        self.assertIsNone(anns[2]["parentAnnouncementId"])
        self.assertTrue(anns[2]["unlinkedFollowUp"])

    def test_16_source_coverage_audit_covers_all_31_sources(self) -> None:
        audit = build_source_coverage_audit()
        self.assertEqual(31, audit["scheduleBaselineCounts"]["totalConfigured"])
        self.assertEqual(31, len(audit["sources"]))
        self.assertTrue(all(s["bypassAttempted"] is False for s in audit["sources"]))

    def test_17_verifier_stage543_passes_and_preserves_artifact(self) -> None:
        snap_path = COLLECTOR_ROOT / "data" / "liyakat_snapshot_v4_reconciled.json.gz"
        if not snap_path.exists():
            self.skipTest("baseline reconciled snapshot not present")
        with tempfile.TemporaryDirectory() as td:
            art_zip = Path(td) / "synthetic_run3.zip"
            with zipfile.ZipFile(art_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(snap_path, arcname="liyakat_snapshot_v6.json.gz")
            sha_before = hashlib.sha256(art_zip.read_bytes()).hexdigest()
            rc, rep = verify_artifact_stage543(art_zip, now_iso=VERIFIED_AT_ISO)
            sha_after = hashlib.sha256(art_zip.read_bytes()).hexdigest()
            self.assertEqual(sha_before, sha_after)
            self.assertEqual(0, rc, [c["name"] for c in rep["checks"] if not c["passed"]])
            self.assertTrue(rep["overallPassed"])
            self.assertEqual("5.4.3", rep["stage"])
            self.assertGreaterEqual(rep["checksTotal"], 22)

    def test_18_execution_lock_linux_fcntl(self) -> None:
        if sys.platform.startswith("win"):
            self.skipTest("fcntl advisory file locking is POSIX/Linux-specific")
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / ".test.lock"
            with ExecutionLock(lp):
                with self.assertRaises(RuntimeError):
                    with ExecutionLock(lp):
                        pass


if __name__ == "__main__":
    unittest.main()
