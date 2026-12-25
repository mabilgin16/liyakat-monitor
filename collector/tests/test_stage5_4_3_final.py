"""Aşama 5.4.3 Final Hedefli Düzeltme Regresyon Testleri.

Zorunlu 7 regresyon testi + canlı adaptör keşif filtresi testi:
1. Aynı başlık + aynı doğrulanmış olay (deterministik birleştirme, URL ve alias koruma)
2. Aynı başlık + farklı sınav tarihleri (ikisi de ayrı korunur, doğrulayıcı geçer)
3. Aynı başlık + farklı alım kampanyaları (ikisi de ayrı korunur, doğrulayıcı geçer)
4. Çözümlenemeyen olay kimliği (`duyuru-1/` vs `duyuru-3/`, birleştirilmez, açıkça incelemeye alınır; bayraksız hal doğrulayıcıda FAIL olur)
5. DHY idari/kura bildirimleri (127, 128, 129, 130, 131 + dönem numarasından bağımsız genel test)
6. Sahil Güvenlik 4 statik referans sayfası (sözleşmeli personel, uzman erbaş, astsubay, subay)
7. Gerçek yeni uzman/asker/sivil alım duyuruları (korunur, karantinaya alınmaz)
8. Canlı adaptör keşif filtresi (`collect_html_listing_adapter` DHY ve statik referans sayfalarını düşürür)
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path

COLLECTOR_ROOT = Path(__file__).resolve().parent.parent
if str(COLLECTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_ROOT))

from collector.dedup_and_validation import (
    deduplicate_campaigns_globally,
    detect_event_identity_conflicts,
)
from collector.live_adapters import collect_html_listing_adapter
from collector.universal_classifier import classify_record
from reconcile_stage5_4_1 import VERIFIED_AT_ISO, reconcile_snapshot_data
from verify_artifact_stage5_4_3 import _run_stage543_checks, verify_artifact_stage543

SHARED_EXAM_TITLE = (
    "Sözleşmeli Bilişim Personeli Sözlü/Uygulamalı Sınava Girmeye Hak Kazananlar Hakkında Duyuru"
)
ISKUR_DUYURU_1_URL = (
    "https://www.iskur.gov.tr/duyurular/"
    "sozlesmeli-bilisim-personeli-sozlu-uygulamali-sinava-girmeye-hak-kazananlar-hakkinda-duyuru-1/"
)
ISKUR_DUYURU_3_URL = (
    "https://www.iskur.gov.tr/duyurular/"
    "sozlesmeli-bilisim-personeli-sozlu-uygulamali-sinava-girmeye-hak-kazananlar-hakkinda-duyuru-3/"
)


class _FakeHtmlResponse(io.BytesIO):
    def __init__(self, html_text: str, url: str, status: int = 200) -> None:
        super().__init__(html_text.encode("utf-8"))
        self._url = url
        self.status = status
        self.headers: dict[str, str] = {}

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "_FakeHtmlResponse":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class Stage543FinalCorrectionTests(unittest.TestCase):
    # 1. Same title + same verified event -> deterministically merged, URLs & aliases preserved
    def test_01_same_title_same_verified_event_merged(self) -> None:
        anns = [
            {
                "id": "iskur_exam_dup_a",
                "sourceId": "iskur",
                "institutionId": "iskur",
                "officialInstitution": "İŞKUR",
                "title": SHARED_EXAM_TITLE,
                "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                "parentAnnouncementId": "iskur_bilisim_2026",
                "selectionDateIso": "2026-12-28",
                "officialAnnouncementUrl": ISKUR_DUYURU_1_URL,
            },
            {
                "id": "iskur_exam_dup_b",
                "sourceId": "iskur_kurum_disi",
                "institutionId": "iskur",
                "officialInstitution": "İŞKUR",
                "title": SHARED_EXAM_TITLE,
                "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                "parentAnnouncementId": "iskur_bilisim_2026",
                "selectionDateIso": "2026-12-28",
                "officialAnnouncementUrl": ISKUR_DUYURU_3_URL,
            },
        ]
        deduped, _, aliases, merges, _ = deduplicate_campaigns_globally(anns, [])
        self.assertEqual(1, len(deduped))
        self.assertEqual(1, len(aliases))
        self.assertEqual(1, len(merges))
        self.assertIn(ISKUR_DUYURU_1_URL, deduped[0]["sourceReferences"])
        self.assertIn(ISKUR_DUYURU_3_URL, deduped[0]["sourceReferences"])
        self.assertEqual(2, len(set(deduped[0]["sourceIds"])))

    # 2. Same title + different examination dates -> both preserved, verifier passes
    def test_02_same_title_different_exam_dates_preserved(self) -> None:
        snap = {
            "snapshotVersion": 8,
            "announcements": [
                {
                    "id": "iskur_324ad6c1a781f48d09377828",
                    "sourceId": "iskur",
                    "institutionId": "iskur",
                    "officialInstitution": "İŞKUR",
                    "title": SHARED_EXAM_TITLE,
                    "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                    "selectionDateIso": "2026-12-20",
                    "officialAnnouncementUrl": ISKUR_DUYURU_1_URL,
                },
                {
                    "id": "iskur_db6a521815134c57d67d8294",
                    "sourceId": "iskur",
                    "institutionId": "iskur",
                    "officialInstitution": "İŞKUR",
                    "title": SHARED_EXAM_TITLE,
                    "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                    "selectionDateIso": "2027-01-12",
                    "officialAnnouncementUrl": ISKUR_DUYURU_3_URL,
                },
            ],
            "positions": [],
        }
        reconciled, rep = reconcile_snapshot_data(
            snap, now_iso=VERIFIED_AT_ISO, include_verified_campaigns=False
        )
        self.assertEqual(2, len(reconciled["announcements"]))
        self.assertEqual(0, rep["identityConflictCount"])
        for ann in reconciled["announcements"]:
            self.assertEqual("DISTINCT_EVENT_VERIFIED", ann["eventIdentityStatus"])
        checks = {c["name"]: c for c in _run_stage543_checks(reconciled, rep, VERIFIED_AT_ISO)}
        self.assertTrue(checks["no_duplicate_examination_announcements"]["passed"])
        self.assertEqual(
            1, len(checks["no_duplicate_examination_announcements"]["actual"]["distinctEventsPreserved"])
        )
        self.assertEqual(
            0, checks["no_duplicate_examination_announcements"]["actual"]["unresolvedEventIdentityConflictsCount"]
        )

    # 3. Same title + different parent recruitment campaigns -> both preserved, verifier passes
    def test_03_same_title_different_campaigns_preserved(self) -> None:
        snap = {
            "snapshotVersion": 8,
            "announcements": [
                {
                    "id": "iskur_parent_a",
                    "sourceId": "iskur",
                    "institutionId": "iskur",
                    "officialInstitution": "İŞKUR",
                    "title": "Türkiye İş Kurumu 2026/1 Bilişim Personeli Alımı",
                    "announcementEvent": "ORIGINAL_RECRUITMENT",
                    "officialAnnouncementUrl": "https://www.iskur.gov.tr/duyurular/bilisim-2026-1/",
                },
                {
                    "id": "iskur_parent_b",
                    "sourceId": "iskur",
                    "institutionId": "iskur",
                    "officialInstitution": "İŞKUR",
                    "title": "Türkiye İş Kurumu 2026/2 Bilişim Personeli Alımı",
                    "announcementEvent": "ORIGINAL_RECRUITMENT",
                    "officialAnnouncementUrl": "https://www.iskur.gov.tr/duyurular/bilisim-2026-2/",
                },
                {
                    "id": "iskur_exam_camp_a",
                    "sourceId": "iskur",
                    "institutionId": "iskur",
                    "officialInstitution": "İŞKUR",
                    "title": SHARED_EXAM_TITLE,
                    "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                    "parentAnnouncementId": "iskur_parent_a",
                    "officialAnnouncementUrl": ISKUR_DUYURU_1_URL,
                },
                {
                    "id": "iskur_exam_camp_b",
                    "sourceId": "iskur",
                    "institutionId": "iskur",
                    "officialInstitution": "İŞKUR",
                    "title": SHARED_EXAM_TITLE,
                    "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                    "parentAnnouncementId": "iskur_parent_b",
                    "officialAnnouncementUrl": ISKUR_DUYURU_3_URL,
                },
            ],
            "positions": [],
        }
        reconciled, rep = reconcile_snapshot_data(
            snap, now_iso=VERIFIED_AT_ISO, include_verified_campaigns=False
        )
        exam_anns = [a for a in reconciled["announcements"] if a["id"].startswith("iskur_exam_camp_")]
        self.assertEqual(2, len(exam_anns))
        self.assertEqual(0, rep["identityConflictCount"])
        for ann in exam_anns:
            self.assertEqual("DISTINCT_EVENT_VERIFIED", ann["eventIdentityStatus"])
        checks = {c["name"]: c for c in _run_stage543_checks(reconciled, rep, VERIFIED_AT_ISO)}
        self.assertTrue(checks["no_duplicate_examination_announcements"]["passed"])
        self.assertEqual(
            1, len(checks["no_duplicate_examination_announcements"]["actual"]["distinctEventsPreserved"])
        )

    # 4. Unresolved event identity (duyuru-1/ vs duyuru-3/ without dates/doc ref/parent)
    def test_04_unresolved_identity_conflict_not_merged_and_queued(self) -> None:
        snap = {
            "snapshotVersion": 8,
            "announcements": [
                {
                    "id": "iskur_324ad6c1a781f48d09377828",
                    "sourceId": "iskur",
                    "institutionId": "iskur",
                    "officialInstitution": "İŞKUR",
                    "title": SHARED_EXAM_TITLE,
                    "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                    "officialAnnouncementUrl": ISKUR_DUYURU_1_URL,
                },
                {
                    "id": "iskur_db6a521815134c57d67d8294",
                    "sourceId": "iskur",
                    "institutionId": "iskur",
                    "officialInstitution": "İŞKUR",
                    "title": SHARED_EXAM_TITLE,
                    "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                    "officialAnnouncementUrl": ISKUR_DUYURU_3_URL,
                },
            ],
            "positions": [],
        }
        reconciled, rep = reconcile_snapshot_data(
            snap, now_iso=VERIFIED_AT_ISO, include_verified_campaigns=False
        )
        # Never merge solely on title!
        self.assertEqual(2, len(reconciled["announcements"]))
        self.assertEqual(2, rep["identityConflictCount"])
        queued_ids = {x["id"] for x in rep["reviewQueue"]["identityConflicts"]}
        self.assertEqual(
            {"iskur_324ad6c1a781f48d09377828", "iskur_db6a521815134c57d67d8294"},
            queued_ids,
        )
        for ann in reconciled["announcements"]:
            self.assertEqual("IDENTITY_CONFLICT_REVIEW_REQUIRED", ann["eventIdentityStatus"])
            self.assertEqual("REVIEW_EVENT_IDENTITY_CONFLICT", ann["triageDisposition"])
            self.assertTrue(ann["identityConflictPartnerIds"])
            self.assertIn("duyuru-1", ann["identityConflictReason"])
            self.assertIn("duyuru-3", ann["identityConflictReason"])

        checks = {c["name"]: c for c in _run_stage543_checks(reconciled, rep, VERIFIED_AT_ISO)}
        exam_chk = checks["no_duplicate_examination_announcements"]
        self.assertTrue(exam_chk["passed"])
        self.assertEqual(1, exam_chk["actual"]["unresolvedEventIdentityConflictsCount"])
        self.assertEqual(
            "QUEUED_FOR_REVIEW_NOT_MERGED",
            exam_chk["actual"]["identityConflictsQueued"][0]["status"],
        )

        # Idempotency check: second reconciliation produces identical conflict state
        reconciled2, rep2 = reconcile_snapshot_data(
            reconciled, now_iso=VERIFIED_AT_ISO, include_verified_campaigns=False
        )
        self.assertEqual(2, len(reconciled2["announcements"]))
        self.assertEqual(2, rep2["identityConflictCount"])

        # Verifier must FAIL if an ambiguous conflict is silently unflagged (not weakening the gate!)
        unflagged_rep = {"reviewQueue": {"potentialGenuineRecruitment": [], "unlinkedFollowUp": [], "identityConflicts": []}, "quarantineBuckets": {"generalInfoPages": [], "confirmedIrrelevant": []}}
        unflagged_checks = {c["name"]: c for c in _run_stage543_checks(snap, unflagged_rep, VERIFIED_AT_ISO)}
        self.assertFalse(unflagged_checks["no_duplicate_examination_announcements"]["passed"])
        self.assertEqual(
            1, len(unflagged_checks["no_duplicate_examination_announcements"]["actual"]["unflaggedIdentityConflicts"])
        )

        # Resolving conflict later with real exam date clears stale conflict metadata
        resolved_anns = [dict(a) for a in reconciled["announcements"]]
        resolved_anns[0]["selectionDateIso"] = "2026-12-20"
        resolved_anns[1]["selectionDateIso"] = "2027-01-15"
        res_stats = detect_event_identity_conflicts(resolved_anns)
        self.assertEqual(0, res_stats["identityConflictRecordsCount"])
        self.assertEqual(2, res_stats["distinctEventsVerifiedCount"])
        for a in resolved_anns:
            self.assertNotIn("identityConflictPartnerIds", a)

    # 5. DHY notifications (periods 127-131 + generic unseen period 135)
    def test_05_dhy_administrative_and_draw_notifications_excluded(self) -> None:
        titles = (
            "127. Dönem Devlet Hizmeti Yükümlülüğü Kurası Münhal Kadrolar ve Duyurusu",
            "128. Dönem Devlet Hizmet Yükümlülüğü (DHY) Tebligatı Hakkında",
            "129. Dönem DHY Bildirim ve Göreve Başlama Duyurusu",
            "130. Dönem DHY'ye Tabi Personel İsim Listesi ve Yerleştirme Sonuçları",
            "131. Dönem Devlet Hizmeti Yükümlülüğü Atama ve Tebligat Bilgilendirmesi",
            "135. Dönem DHY İdari İşlemler Hakkında Duyuru",
        )
        for title in titles:
            res = classify_record(
                title=title,
                institution="T.C. Sağlık Bakanlığı",
                source_id="saglik",
                url="https://yhgm.saglik.gov.tr/TR-99999/dhy-duyurusu.html",
                now_iso=VERIFIED_AT_ISO,
            )
            self.assertTrue(res["isExcludedNonRecruitment"], title)
            self.assertFalse(res["isActiveOpportunity"], title)
            self.assertEqual("QUARANTINE_IRRELEVANT", res["triageDisposition"], title)
            self.assertIn(
                res["announcementEvent"],
                ("EXISTING_EMPLOYEE_NOTICE", "INTERNAL_PERSONNEL_TRANSFER"),
                title,
            )

        # Ensure reconciliation removes all 5 periods (127-131) from active & potential recruitment
        snap = {
            "snapshotVersion": 8,
            "announcements": [
                {
                    "id": f"saglik_dhy_{p}",
                    "sourceId": "saglik",
                    "officialInstitution": "T.C. Sağlık Bakanlığı",
                    "title": f"{p}. Dönem Devlet Hizmeti Yükümlülüğü Bildirim ve Tebligat Duyurusu",
                    "officialAnnouncementUrl": f"https://yhgm.saglik.gov.tr/TR-{p}/dhy.html",
                }
                for p in (127, 128, 129, 130, 131)
            ],
            "positions": [],
        }
        reconciled, rep = reconcile_snapshot_data(
            snap, now_iso=VERIFIED_AT_ISO, include_verified_campaigns=False
        )
        self.assertEqual(0, len(reconciled["announcements"]))
        self.assertEqual(0, len(rep["reviewQueue"]["potentialGenuineRecruitment"]))
        self.assertEqual(5, len(rep["quarantineBuckets"]["confirmedIrrelevant"]))
        checks = {c["name"]: c for c in _run_stage543_checks(reconciled, rep, VERIFIED_AT_ISO)}
        self.assertTrue(checks["no_dhy_or_coast_guard_static_pages_as_potential_recruitment"]["passed"])

    # 6. Coast Guard 4 static reference pages
    def test_06_coast_guard_static_reference_pages_quarantined(self) -> None:
        cases = (
            ("Sözleşmeli Personel Temini", "https://www.sg.gov.tr/sozlesmeli-personel-temini"),
            ("Uzman Erbaş Temini", "https://www.sg.gov.tr/uzman-erbas-temini"),
            ("Astsubay Temini", "https://www.sg.gov.tr/astsubay-temini"),
            ("Subay Temini", "https://www.sg.gov.tr/subay-temini"),
            ("Sahil Güvenlik Komutanlığı Sözleşmeli Personel Temini", "https://www.sg.gov.tr/sozlesmeli-personel-temini"),
            ("Sahil Güvenlik Komutanlığı Uzman Erbaş Temini", "https://www.sg.gov.tr/uzman-erbas-temini"),
            ("Sahil Güvenlik Komutanlığı Astsubay Temini", "https://www.sg.gov.tr/astsubay-temini"),
            ("Sahil Güvenlik Komutanlığı Subay Temini", "https://www.sg.gov.tr/subay-temini"),
        )
        for title, url in cases:
            res = classify_record(
                title=title,
                institution="Sahil Güvenlik Komutanlığı",
                source_id="sg",
                url=url,
                now_iso=VERIFIED_AT_ISO,
            )
            self.assertEqual("GENERAL_INFORMATION", res["announcementEvent"], title)
            self.assertEqual("GENERAL_INSTITUTIONAL_INFO", res["universalCategory"], title)
            self.assertEqual("QUARANTINE_GENERAL_INFO", res["triageDisposition"], title)
            self.assertTrue(res["isExcludedNonRecruitment"], title)

        snap = {
            "snapshotVersion": 8,
            "announcements": [
                {
                    "id": f"sg_ref_{idx}",
                    "sourceId": "sg",
                    "officialInstitution": "Sahil Güvenlik Komutanlığı",
                    "title": title,
                    "officialAnnouncementUrl": url,
                }
                for idx, (title, url) in enumerate(cases[:4])
            ],
            "positions": [],
        }
        reconciled, rep = reconcile_snapshot_data(
            snap, now_iso=VERIFIED_AT_ISO, include_verified_campaigns=False
        )
        self.assertEqual(0, len(reconciled["announcements"]))
        self.assertEqual(0, len(rep["reviewQueue"]["potentialGenuineRecruitment"]))
        self.assertEqual(4, len(rep["quarantineBuckets"]["generalInfoPages"]))

    # 7. Genuine new specialized recruitment announcements remain ORIGINAL_RECRUITMENT
    def test_07_genuine_new_specialized_recruitments_preserved(self) -> None:
        sg_real = classify_record(
            title="Sahil Güvenlik Komutanlığı 2026 Yılı Astsubay Temini (200 Personel)",
            institution="Sahil Güvenlik Komutanlığı",
            source_id="sg",
            url="https://www.sg.gov.tr/2026-yili-astsubay-temini-ilani",
            app_start="2026-12-20",
            app_end="2026-12-30",
            quota=200,
            now_iso=VERIFIED_AT_ISO,
        )
        self.assertEqual("ORIGINAL_RECRUITMENT", sg_real["announcementEvent"])
        self.assertEqual("MILITARY_RECRUITMENT", sg_real["employmentType"])
        self.assertFalse(sg_real["isExcludedNonRecruitment"])
        self.assertTrue(sg_real["isActiveOpportunity"])

        sg_dated_no_quota = classify_record(
            title="2026 Yılı Uzman Erbaş Temini Başvuru İlanı",
            institution="Sahil Güvenlik Komutanlığı",
            source_id="sg",
            url="https://www.sg.gov.tr/2026-uzman-erbas-temin-ilani",
            now_iso=VERIFIED_AT_ISO,
        )
        self.assertEqual("ORIGINAL_RECRUITMENT", sg_dated_no_quota["announcementEvent"])
        self.assertFalse(sg_dated_no_quota["isExcludedNonRecruitment"])

        moh_real = classify_record(
            title="Taşra Teşkilatı Hizmet Birimlerinde İstihdam Edilmek Üzere 8.939 Sürekli İşçi Alım İlanı",
            institution="T.C. Sağlık Bakanlığı",
            source_id="saglik",
            url="https://yhgm.saglik.gov.tr/TR-129336/8939-surekli-isci.html",
            app_start="2026-12-22",
            app_end="2026-12-28",
            quota=8939,
            now_iso=VERIFIED_AT_ISO,
        )
        self.assertEqual("ORIGINAL_RECRUITMENT", moh_real["announcementEvent"])
        self.assertEqual("PUBLIC_PERMANENT_WORKER", moh_real["employmentType"])
        self.assertFalse(moh_real["isExcludedNonRecruitment"])

    # 8. Live adapter filters out DHY and Coast Guard static pages at discovery time
    def test_08_live_adapter_filters_dhy_and_static_reference_pages(self) -> None:
        listing_url = "https://www.sg.gov.tr/personel-temini"
        fake_html = """
        <html><body>
          <a href="/sozlesmeli-personel-temini">Sahil Güvenlik Komutanlığı Sözleşmeli Personel Temini</a>
          <a href="/uzman-erbas-temini">Sahil Güvenlik Komutanlığı Uzman Erbaş Temini</a>
          <a href="/astsubay-temini">Sahil Güvenlik Komutanlığı Astsubay Temini</a>
          <a href="/subay-temini">Sahil Güvenlik Komutanlığı Subay Temini</a>
          <a href="/dhy-127">127. Dönem Devlet Hizmeti Yükümlülüğü Duyurusu</a>
          <a href="/2026-yili-subay-alimi-ilani">Sahil Güvenlik Komutanlığı 2026 Yılı Subay Alımı İlanı (100 Personel)</a>
        </body></html>
        """
        res = collect_html_listing_adapter(
            source_id="sg",
            institution_name="Sahil Güvenlik Komutanlığı",
            listing_url=listing_url,
            category="ASKERI_GUVENLIK",
            max_detail_fetches=0,
            opener=lambda req, timeout=12: _FakeHtmlResponse(fake_html, req.full_url),
            reference_date=date(2026, 12, 23),
        )
        kept_titles = [a["title"] for a in res["announcements"]]
        self.assertEqual(1, len(kept_titles))
        self.assertIn("2026 Yılı Subay Alımı", kept_titles[0])
        self.assertFalse(any("Devlet Hizmeti" in t or "DHY" in t for t in kept_titles))
        self.assertGreaterEqual(res["filtered_out"].get("GENERAL_INFORMATION", 0), 3)

    # 9. End-to-end verifier on synthetic Run #5-like ZIP containing ambiguous duyuru-1/ & duyuru-3/
    def test_09_verifier_end_to_end_surfaces_conflict_and_preserves_artifact(self) -> None:
        snap_path = COLLECTOR_ROOT / "data" / "liyakat_snapshot_v4_reconciled.json.gz"
        if not snap_path.exists():
            self.skipTest("baseline reconciled snapshot not present")
        import gzip
        with gzip.open(snap_path, "rt", encoding="utf-8") as gz:
            base_snap = json.load(gz)
        base_snap["announcements"].extend([
            {
                "id": "iskur_324ad6c1a781f48d09377828",
                "sourceId": "iskur",
                "institutionId": "iskur",
                "officialInstitution": "İŞKUR",
                "title": SHARED_EXAM_TITLE,
                "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                "officialAnnouncementUrl": ISKUR_DUYURU_1_URL,
            },
            {
                "id": "iskur_db6a521815134c57d67d8294",
                "sourceId": "iskur",
                "institutionId": "iskur",
                "officialInstitution": "İŞKUR",
                "title": SHARED_EXAM_TITLE,
                "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                "officialAnnouncementUrl": ISKUR_DUYURU_3_URL,
            },
        ])
        with tempfile.TemporaryDirectory() as td:
            syn_gz = Path(td) / "liyakat_snapshot_v8.json.gz"
            with gzip.open(syn_gz, "wt", encoding="utf-8") as gz:
                json.dump(base_snap, gz, ensure_ascii=False)
            art_zip = Path(td) / "synthetic_run5_v8.zip"
            with zipfile.ZipFile(art_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(syn_gz, arcname="liyakat_snapshot_v8.json.gz")
            sha_before = hashlib.sha256(art_zip.read_bytes()).hexdigest()
            rc, rep = verify_artifact_stage543(art_zip, now_iso=VERIFIED_AT_ISO)
            sha_after = hashlib.sha256(art_zip.read_bytes()).hexdigest()
            self.assertEqual(sha_before, sha_after)
            self.assertEqual(0, rc, [c["name"] for c in rep["checks"] if not c["passed"]])
            self.assertEqual("stage5.4.3-final", rep["correctionPatch"])
            self.assertEqual(2, rep["unresolvedEventIdentityConflictsCount"])
            self.assertEqual(24, rep["checksTotal"])


if __name__ == "__main__":
    unittest.main()
