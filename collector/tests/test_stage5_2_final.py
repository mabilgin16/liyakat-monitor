from __future__ import annotations

import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collector.historical_discovery import (
    classify_list_kind_from_text,
    classify_score_kind_from_text,
    discover_institutional_aggregate_results,
    discover_osym_result_candidates,
    merge_historical_archive_records,
    validate_no_pii_in_historical_record,
)
from collector.live_adapters import extract_positions_from_announcement_text
from publish_snapshot import build_publication_manifest


class TestStage52Final(unittest.TestCase):

    def test_osym_result_discovery_finds_new_period_and_skips_archived(self) -> None:
        html = """
        <a href="https://www.osym.gov.tr/kpss-2026-1-yerlestirme-sonuclari">KPSS-2026/1 Yerleştirme Sonuçlarına İlişkin Sayısal Bilgiler</a>
        <a href="https://www.osym.gov.tr/kpss-2026-2-yerlestirme-sonuclari">KPSS-2026/2 Bazı Kamu Kurumları Yerleştirme Sonuçları ve En Küçük ve En Büyük Puanlar</a>
        """
        cands = discover_osym_result_candidates(
            html,
            already_archived_periods={"KPSS-2026/1"},
        )
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["period_code"], "KPSS-2026/2")

    def test_institutional_discovery_rejects_candidate_name_lists(self) -> None:
        html = """
        <a href="https://pgm.adalet.gov.tr/taban-puan-ozet">2026 Sözleşmeli Personel Yerleştirme Sonuçları Taban Puan Özeti</a>
        <a href="https://pgm.adalet.gov.tr/isim-listesi">2026 Aday İsim Listesi ve Sonuçları</a>
        """
        cands = discover_institutional_aggregate_results("adalet", html, "https://pgm.adalet.gov.tr/")
        self.assertEqual(len(cands), 1)
        self.assertIn("Taban Puan", cands[0]["title"])

    def test_score_kind_and_list_kind_separation(self) -> None:
        self.assertEqual(classify_score_kind_from_text("Başvuru asgari KPSS puanı 70"), "APPLICATION_MIN_KPSS")
        self.assertEqual(classify_score_kind_from_text("Mülakata çağrılan son aday KPSS"), "SHORTLISTED_KPSS")
        self.assertEqual(classify_score_kind_from_text("Asıl liste son yerleşen KPSS"), "ADMITTED_MAIN_KPSS")
        self.assertEqual(classify_score_kind_from_text("Yedek liste KPSS taban"), "RESERVE_KPSS")
        self.assertEqual(classify_score_kind_from_text("Yazılı sınav puanı"), "WRITTEN_EXAM")
        self.assertEqual(classify_score_kind_from_text("Sözlü mülakat puanı"), "INTERVIEW")
        self.assertEqual(classify_score_kind_from_text("Nihai ağırlıklı başarı puanı"), "FINAL_WEIGHTED")
        self.assertEqual(classify_list_kind_from_text("Yedek Liste"), "RESERVE")
        self.assertEqual(classify_list_kind_from_text("Asıl Liste"), "MAIN")

    def test_zero_pii_validation_rejects_names_and_tckn(self) -> None:
        ok, _ = validate_no_pii_in_historical_record({
            "p": "KPSS-2026/1", "c": "123456789", "i": "T.C. Sağlık Bakanlığı",
            "t": "Hemşire", "sk": "CENTRAL_PLACEMENT_MIN_KPSS", "lk": "CENTRAL",
        })
        self.assertTrue(ok)

        bad_key, reasons = validate_no_pii_in_historical_record({
            "p": "KPSS-2026/1", "c": "123456789", "candidate_name": "Ahmet Yılmaz",
        })
        self.assertFalse(bad_key)
        self.assertTrue(any("candidate_name" in r for r in reasons))

        bad_tckn, reasons2 = validate_no_pii_in_historical_record({
            "p": "KPSS-2026/1", "c": "123456789", "nt": "12345678901 numaralı aday",
        })
        self.assertFalse(bad_tckn)
        self.assertTrue(any("11 haneli" in r for r in reasons2))

    def test_merge_preserves_null_for_unfilled_positions(self) -> None:
        base = {"schemaVersion": 1, "historicalVersion": 4, "periods": [], "results": []}
        merged, rep = merge_historical_archive_records(
            base_archive=base,
            new_periods=[{"periodCode": "KPSS-2026/1", "title": "Test", "complete": True}],
            new_results=[{
                "p": "KPSS-2026/1", "c": "999000111", "i": "Kurum A",
                "t": "Mühendis", "e": "LISANS", "s": "KPSSP3",
                "v": 2, "pl": 0, "u": 2, "mn": 72.5, "mx": 75.0,
            }],
        )
        self.assertEqual(rep["accepted_new_results"], 1)
        row = merged["results"][0]
        self.assertIsNone(row["mn"])
        self.assertIsNone(row["mx"])

    def test_multi_group_extraction_vs_umbrella_review_required(self) -> None:
        multi_body = (
            "Kurumumuza 5 Mühendis (Lisans KPSSP3), "
            "10 Büro Personeli (Ön Lisans KPSSP93), "
            "3 Şoför (Ortaöğretim KPSSP94) alınacaktır."
        )
        pos_multi = extract_positions_from_announcement_text(
            announcement_id="ann_multi", source_id="adalet", institution_name="Adalet",
            title="18 Sözleşmeli Personel Alımı", body_text=multi_body,
            source_url="https://pgm.adalet.gov.tr/1", default_category="SOZLESMELI_PERSONEL",
        )
        self.assertEqual(len(pos_multi), 3)
        titles = {p["positionTitle"] for p in pos_multi}
        self.assertTrue(any("Mühendis" in t for t in titles))
        self.assertTrue(any("Büro Personeli" in t for t in titles))
        self.assertTrue(any("Şoför" in t for t in titles))

        umbrella = extract_positions_from_announcement_text(
            announcement_id="ann_cte", source_id="cte_adalet", institution_name="CTE",
            title="334 Sözleşmeli Personel Alım İlanı", body_text="Başvurular e-Devlet üzerinden alınacaktır.",
            source_url="https://cte.adalet.gov.tr/1", default_category="SOZLESMELI_PERSONEL",
        )
        self.assertEqual(len(umbrella), 1)
        self.assertEqual(umbrella[0]["extractionStatus"], "REVIEW_REQUIRED")

    def test_production_manifest_fails_safely_when_signing_key_missing(self) -> None:
        snap_path = ROOT / "data" / "liyakat_snapshot_v3.json.gz"
        if not snap_path.exists():
            self.skipTest("Baseline snapshot missing")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                build_publication_manifest(
                    snapshot_gz=snap_path,
                    dist_dir=Path(tmp) / "dist",
                    state_path=Path(tmp) / "state.json",
                    private_key_pem=None,
                    require_signing_key=True,
                )

    def test_verified_five_year_historical_archive_integrity(self) -> None:
        v5_path = ROOT / "data" / "liyakat_historical_v5.json.gzbin"
        if not v5_path.exists():
            self.skipTest("v5 archive not present")
        with gzip.open(v5_path, "rt", encoding="utf-8") as f:
            data = json.load(f)
        period_codes = {p["periodCode"] for p in data["periods"]}
        self.assertEqual(len(period_codes), 9)
        self.assertIn("KPSS-2022/1", period_codes)
        self.assertIn("KPSS-2026/1", period_codes)
        self.assertEqual(len(data["results"]), 10980)
        unfilled_with_score = [r for r in data["results"] if r.get("pl") == 0 and r.get("mn") is not None]
        self.assertEqual(len(unfilled_with_score), 0)
        null_count = sum(1 for r in data["results"] if r.get("mn") is None)
        self.assertEqual(null_count, 33)


if __name__ == "__main__":
    unittest.main()
