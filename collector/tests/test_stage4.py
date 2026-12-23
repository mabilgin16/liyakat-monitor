"""Stage 4 regression tests for active code audit, official historical PDF reconciliation, and HMB salary source."""
from __future__ import annotations

import gzip
import hashlib
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestStage4AuditsAndHistoricalData(unittest.TestCase):
    def test_active_code_coverage_audit(self) -> None:
        p = ROOT / "data" / "stage4_active_code_and_missed_audit.json"
        self.assertTrue(p.exists(), "stage4_active_code_and_missed_audit.json must exist")
        audit = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(audit["active_distinct_codes_total"], 240)
        self.assertEqual(audit["unsupported_active_codes_count"], 41)
        self.assertEqual(audit["unsupported_positions_union"], 831)
        self.assertEqual(audit["unsupported_vacancies_union"], 1520)
        self.assertEqual(len(audit["unsupported_active_codes"]), 41)
        for item in audit["unsupported_active_codes"]:
            self.assertTrue(item["code"])
            self.assertTrue(item["unsupported_reason"])
            self.assertFalse(item["executable_mandatory_rule"])
        # Verify 16:00 info update deadline was captured from genel-bilgiler p.3
        self.assertEqual(audit["genel_bilgiler_verified_rules"]["info_update_deadline_page"], 3)

    def test_historical_pdfs_100_percent_reconciled(self) -> None:
        p = ROOT / "data" / "historical_placements_v4.json"
        self.assertTrue(p.exists(), "historical_placements_v4.json must exist")
        data = json.loads(p.read_text(encoding="utf-8"))
        rec = data["reconciliation"]
        self.assertEqual(len(rec), 9)
        for key, stats in rec.items():
            self.assertTrue(stats["exact_reconciled"], f"{key} failed exact reconciliation: {stats}")
            self.assertEqual(stats["unparsed_lines_count"], 0, f"{key} had unparsed lines")
        self.assertEqual(data["totalParsedRows"], 4305)
        # Salary circular metadata matches HMB 03.07.2026 Sira No: 5
        sal = data["salaryCircular"]
        self.assertEqual(sal["circularDateIso"], "2026-07-03")
        self.assertAlmostEqual(sal["monthlyCoefficient"], 1.575512, places=6)
        self.assertAlmostEqual(sal["baseSalaryCoefficient"], 25.794915, places=6)
        self.assertAlmostEqual(sal["sidePaymentCoefficient"], 0.499649, places=6)

    def test_compact_asset_integrity_and_null_unfilled_score(self) -> None:
        asset = ROOT.parent / "app" / "src" / "main" / "assets" / "snapshots" / "liyakat_historical_v4.json.gzbin"
        if not asset.exists():
            self.skipTest("Android asset directory not bundled in standalone collector package")
        size = asset.stat().st_size
        self.assertLess(size, 150_000, f"Historical asset too large: {size} bytes")
        with gzip.open(asset, "rt", encoding="utf-8") as f:
            payload = json.load(f)
        rows = payload["results"]
        self.assertEqual(len(rows), 4305)
        # Verify completely unfilled YOK row uses null/None, NEVER 0
        yok = [r for r in rows if r["p"] == "KPSS-2026/1" and r["c"] == "301017843"]
        self.assertEqual(len(yok), 1)
        self.assertEqual(yok[0]["pl"], 0)
        self.assertEqual(yok[0]["u"], 1)
        self.assertIsNone(yok[0]["mn"])
        self.assertIsNone(yok[0]["mx"])

    def test_historical_archive_sha256_manifest(self) -> None:
        manifest_path = ROOT / "archive" / "historical" / "manifest.json"
        if not manifest_path.exists():
            self.skipTest("Raw official PDF archive not bundled in standalone collector package")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["documents"]), 13)
        for doc in manifest["documents"]:
            fp = ROOT / "archive" / "historical" / doc["file"]
            self.assertTrue(fp.exists(), f"Missing archived PDF: {fp}")
            actual_sha = hashlib.sha256(fp.read_bytes()).hexdigest()
            self.assertEqual(actual_sha, doc["sha256"])


if __name__ == "__main__":
    unittest.main()
