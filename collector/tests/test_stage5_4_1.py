"""Aşama 5.4.1 Regresyon ve Veri Mutabakatı Testleri."""
from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collector.turkish_numbers import parse_turkish_integer_vacancy
from collector.universal_classifier import classify_record
from manifest_verify import sign_manifest_ecdsa_p256, verify_manifest_file
from reconcile_stage5_4_1 import reconcile_snapshot_data, sanitize_monitor_state


class Stage541RegressionTests(unittest.TestCase):
    def test_turkish_grouped_numbers_saglik_8939_and_1351(self) -> None:
        r1 = parse_turkish_integer_vacancy("8.939", context_after="sürekli işçi")
        self.assertEqual(r1.value, 8939)
        r2 = parse_turkish_integer_vacancy("1.351", context_after="TEMİZLİK GÖREVLİSİ")
        self.assertEqual(r2.value, 1351)
        r3 = parse_turkish_integer_vacancy("7.209", context_after="TEMİZLİK GÖREVLİSİ")
        self.assertEqual(r3.value, 7209)
        self.assertEqual(7209 + 874 + 856, 8939)

    def test_civilian_egm_msb_never_classified_as_police_or_military(self) -> None:
        egm_worker = classify_record(
            title="EGM Merkez ve Taşra Teşkilatında İŞKUR Aracılığıyla 16 Sürekli İşçi Alımı",
            institution="Emniyet Genel Müdürlüğü",
            source_id="egm",
            body_snippet="4857 sayılı İş Kanunu kapsamında",
            app_start="2026-11-23",
            app_end="2026-11-27",
            now_iso="2026-12-23T12:00:00+03:00",
        )
        self.assertEqual(egm_worker["employmentType"], "PUBLIC_PERMANENT_WORKER")
        self.assertNotEqual(egm_worker["employmentType"], "POLICE_RECRUITMENT")
        self.assertEqual(egm_worker["campaignState"], "APPLICATION_CLOSED")
        self.assertFalse(egm_worker["isActiveOpportunity"])
        self.assertFalse(egm_worker["canNotifyNewOpportunity"])

        msb_worker = classify_record(
            title="MSB Taşra Birimleri İçin Sürekli İşçi Alımı",
            institution="Millî Savunma Bakanlığı",
            source_id="msb",
        )
        self.assertEqual(msb_worker["employmentType"], "PUBLIC_PERMANENT_WORKER")
        self.assertNotEqual(msb_worker["employmentType"], "MILITARY_RECRUITMENT")

        pomem = classify_record(
            title="32. Dönem POMEM Polis Memuru Adayı Alımı",
            institution="Polis Akademisi",
            source_id="pa",
        )
        self.assertEqual(pomem["employmentType"], "POLICE_RECRUITMENT")

    def test_condolence_news_and_follow_up_events_excluded_from_opportunities(self) -> None:
        condolence = classify_record(
            title="Vefat Eden Personelimiz İçin Başsağlığı Mesajı",
            institution="Ceza ve Tevkifevleri Genel Müdürlüğü",
            source_id="cte",
        )
        self.assertEqual(condolence["announcementEvent"], "UNRELATED_NEWS")
        self.assertTrue(condolence["isExcludedNonRecruitment"])
        self.assertFalse(condolence["canNotifyNewOpportunity"])

        lottery = classify_record(
            title="16 Sürekli İşçi Alımı Noter Kura Sonucu",
            institution="Emniyet Genel Müdürlüğü",
            source_id="egm",
        )
        self.assertEqual(lottery["announcementEvent"], "LOTTERY_RESULT")
        self.assertTrue(lottery["isFollowUpEvent"])
        self.assertFalse(lottery["canNotifyNewOpportunity"])

        unknown_dates = classify_record(
            title="Yeni Sözleşmeli Personel Alımı İlanı",
            institution="Örnek Bakanlık",
            app_start=None,
            app_end=None,
        )
        self.assertEqual(unknown_dates["campaignState"], "REVIEW_REQUIRED")
        self.assertFalse(unknown_dates["isActiveOpportunity"])

    def test_reconciliation_campaign_dedup_and_idempotency(self) -> None:
        v3_path = ROOT / "data" / "liyakat_snapshot_v3.json.gz"
        with gzip.open(v3_path, "rt", encoding="utf-8") as f:
            v3 = json.load(f)

        rec1, rep1 = reconcile_snapshot_data(v3, now_iso="2026-12-23T12:00:00+03:00")
        rec2, rep2 = reconcile_snapshot_data(rec1, now_iso="2026-12-23T12:00:00+03:00")

        # İdempotent: 2. çalıştırma birebir aynı sayıda kayıt üretir
        self.assertEqual(len(rec1["announcements"]), len(rec2["announcements"]))
        self.assertEqual(len(rec1["positions"]), len(rec2["positions"]))
        self.assertEqual(rep1["totalUniqueCampaignQuota"], rep2["totalUniqueCampaignQuota"])
        self.assertEqual(rep1["removedInvalidCount"], 2)

        # Sağlık 8.939
        saglik_pos = [p for p in rec1["positions"] if p.get("announcementId") == "saglik_2026_8939_surekli_isci"]
        self.assertEqual(sum(p["quota"] for p in saglik_pos), 8939)
        self.assertTrue(all(p["kpssStatus"] == "KPSS_FREE_VERIFIED" for p in saglik_pos))

        # EGM 16: tek kampanya, 4 duyuru, tek kota = 16, PUBLIC_PERMANENT_WORKER, APPLICATION_CLOSED
        egm_anns = [a for a in rec1["announcements"] if a.get("campaignId") == "egm_2026_16_surekli_isci"]
        self.assertEqual(len(egm_anns), 4)
        self.assertTrue(all(a["employmentType"] == "PUBLIC_PERMANENT_WORKER" for a in egm_anns))
        self.assertTrue(all(a["campaignState"] == "APPLICATION_CLOSED" for a in egm_anns))
        self.assertEqual(sum(a.get("totalQuota", 0) for a in egm_anns), 16)

        # CTE 334: tek kampanya, 3 duyuru (asıl + uzatma + sonuç), tek kota = 334, APPLICATION_CLOSED
        cte_anns = [a for a in rec1["announcements"] if a.get("campaignId") == "cte_2026_334_sozlesmeli"]
        self.assertEqual(len(cte_anns), 3)
        self.assertTrue(all(a["campaignState"] == "APPLICATION_CLOSED" for a in cte_anns))
        self.assertEqual(sum(a.get("totalQuota", 0) for a in cte_anns), 334)

        # Adalet 18: 5 grup, toplam 18, KPSS-2026 P3 >= 60
        ad18_pos = [p for p in rec1["positions"] if p.get("announcementId") == "adalet_2026_18_muhendis"]
        self.assertEqual(len(ad18_pos), 5)
        self.assertEqual(sum(p["quota"] for p in ad18_pos), 18)
        self.assertTrue(all(p["kpssType"] == "KPSSP3" and p["kpssExamYear"] == 2026 and p["minimumScore"] == 60.0 for p in ad18_pos))

        # Adalet 22: 6 grup, toplam 22, KPSS_FREE DEĞİL!
        ad22_pos = [p for p in rec1["positions"] if p.get("announcementId") == "adalet_2026_22_bilisim"]
        self.assertEqual(len(ad22_pos), 6)
        self.assertEqual(sum(p["quota"] for p in ad22_pos), 22)
        self.assertTrue(all(p["kpssStatus"] == "KPSS_RANKING_DEFAULT_70_RULE" for p in ad22_pos))

        # Eski kopya Adalet duyuruları silindi
        ann_ids = {a["id"] for a in rec1["announcements"]}
        self.assertNotIn("adalet_9c2435c0a657ba23f86144b1", ann_ids)
        self.assertNotIn("adalet_ea3632af67442ce894008567", ann_ids)

    def test_sanitize_monitor_state_prevents_stale_reappearance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "monitor_state.json"
            sp.write_text(json.dumps({
                "seen_announcements": {
                    "saglik_431a5e79fc47fb2b00f46938": {"title": "Sözleşmeli Personel Kuraları"},
                    "valid_ann_1": {"title": "Valid"},
                }
            }), encoding="utf-8")
            cleaned = sanitize_monitor_state(sp, {"saglik_431a5e79fc47fb2b00f46938"})
            self.assertEqual(cleaned, 1)
            after = json.loads(sp.read_text(encoding="utf-8"))
            self.assertNotIn("saglik_431a5e79fc47fb2b00f46938", after["seen_announcements"])
            self.assertIn("valid_ann_1", after["seen_announcements"])

    def test_historical_archive_integrity_10980_records(self) -> None:
        hist_path = ROOT / "data" / "liyakat_historical_v5.json.gzbin"
        self.assertTrue(hist_path.exists())
        actual_sha = hashlib.sha256(hist_path.read_bytes()).hexdigest()
        self.assertEqual(
            actual_sha,
            "405f138da326c593435c0d73875c252617860f1f7261d4b5bf825de48795b803",
        )
        with gzip.open(hist_path, "rt", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data["results"]), 10980)

    def test_manifest_verify_rejects_missing_files_and_bad_signature(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            priv = d / "priv.pem"
            pub = d / "pub.pem"
            subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(priv)], check=True)
            subprocess.run(["openssl", "ec", "-in", str(priv), "-pubout", "-out", str(pub)], check=True)

            manifest = {
                "schemaVersion": 1,
                "repository": "mabilgin16/liyakat-monitor",
                "snapshotVersion": 4,
                "snapshotSha256": "a" * 64,
                "snapshotSizeBytes": 123,
                "fullSnapshotUrl": "https://github.com/mabilgin16/liyakat-monitor/releases/latest/download/liyakat_snapshot_v4.json.gz",
                "historicalAssetUrl": "https://github.com/mabilgin16/liyakat-monitor/releases/latest/download/liyakat_historical_v5.json.gzbin",
                "historicalSha256": "b" * 64,
                "historicalSizeBytes": 456,
                "privacyGuarantee": "PUBLIC_RECRUITMENT_DATA_ONLY_NO_PII",
            }
            signed = sign_manifest_ecdsa_p256(manifest, priv.read_text(encoding="utf-8"))
            mp = d / "manifest.json"
            mp.write_text(json.dumps(signed), encoding="utf-8")

            ok, errs = verify_manifest_file(
                mp, dist_dir=d, public_key_pem=pub.read_text(encoding="utf-8"),
                require_signature=True, require_files=True,
            )
            self.assertFalse(ok)
            self.assertTrue(any("Required snapshot file missing" in e for e in errs))
            self.assertTrue(any("Required historical archive file missing" in e for e in errs))

            # Tampered signature rejection
            tampered = dict(signed)
            tampered["snapshotVersion"] = 5
            mp.write_text(json.dumps(tampered), encoding="utf-8")
            ok2, errs2 = verify_manifest_file(
                mp, dist_dir=d, public_key_pem=pub.read_text(encoding="utf-8"),
                require_signature=True,
            )
            self.assertFalse(ok2)
            self.assertTrue(any("mismatch" in e.lower() or "verification failed" in e.lower() for e in errs2))


if __name__ == "__main__":
    unittest.main()
