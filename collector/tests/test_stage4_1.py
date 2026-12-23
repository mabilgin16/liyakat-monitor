"""Stage 4.1 comprehensive audit tests for 45 active codes, 3 complete OSYM periods, cross-period matching, and backlog."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestStage41Audit(unittest.TestCase):
    def test_all_45_active_codes_audited_with_evidence(self) -> None:
        audit_path = ROOT / "data" / "stage4_1_active_45_codes_audit.json"
        self.assertTrue(audit_path.exists(), "stage4_1_active_45_codes_audit.json must exist")
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        self.assertEqual(audit["total_audited_codes"], 45)
        self.assertEqual(audit["partially_executable_count"], 4)
        self.assertEqual(audit["manual_review_count"], 41)
        self.assertGreaterEqual(audit["genel_bilgiler_referenced_count"], 25)

        by_code = {c["code"]: c for c in audit["codes"]}
        # Ensure exact YDS levels grounded in official descriptions
        self.assertIn("YDS A", by_code["7107"]["mandatory_conditions"][0])
        self.assertIn("YDS D", by_code["7113"]["mandatory_conditions"][0])
        self.assertIn("YDS E", by_code["7115"]["mandatory_conditions"][0])

        # Verify working-condition declarations are NOT flagged as self-sufficient PASS
        for wc_code in ("7257", "7248", "7247"):
            self.assertFalse(by_code[wc_code]["candidate_declaration_sufficient"])
            self.assertTrue(by_code[wc_code]["independent_verification_required"])

        # Driving license hierarchy p.15 verified
        dl = audit["driving_license_hierarchy_audit"]
        self.assertIn(15, dl["pages_checked"])
        self.assertIn("DE", dl["equivalence_rules_verified_summary"]["6506_B"])
        self.assertIn("CE", dl["equivalence_rules_verified_summary"]["6510_C"])
        self.assertIn("DE", dl["equivalence_rules_verified_summary"]["6514_D"])

    def test_three_complete_periods_and_cross_period_matching(self) -> None:
        hist_path = ROOT / "data" / "historical_placements_v4.json"
        data = json.loads(hist_path.read_text(encoding="utf-8"))
        periods = {p["periodCode"]: p for p in data["periods"]}
        self.assertEqual(set(periods.keys()), {"KPSS-2025/1", "KPSS-2025/2", "KPSS-2026/1"})
        for pcode, meta in periods.items():
            self.assertTrue(meta["complete"], f"{pcode} must be complete")
            self.assertEqual(set(meta["educationLevelsCovered"]), {"LISANS", "ONLISANS", "ORTAOGRETIM"})

        # Verify institution-extraction fix produced genuine EXACT and STRONGLY comparable matches
        summary = data["comparisonSummary"]
        self.assertGreater(summary.get("EXACT_COMPARABLE", 0), 50)
        self.assertGreater(summary.get("STRONGLY_COMPARABLE", 0), 0)

    def test_stage5_backfill_backlog_documented(self) -> None:
        backlog_path = ROOT / "data" / "stage5_backfill_backlog.json"
        self.assertTrue(backlog_path.exists())
        backlog = json.loads(backlog_path.read_text(encoding="utf-8"))
        self.assertEqual(len(backlog["completed_verified_periods"]), 9)
        self.assertEqual(len(backlog["remaining_backlog"]), 0)
        self.assertIn("KPSS-2024/2", [b["period_code"] for b in backlog["completed_verified_periods"]])
        self.assertIn("KPSS-2022/1", [b["period_code"] for b in backlog["completed_verified_periods"]])
        self.assertIn("KPSS-2026/2", [b["period_code"] for b in backlog["upcoming_watch"]])


if __name__ == "__main__":
    unittest.main()
