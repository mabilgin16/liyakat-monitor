import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import monitor_service as ms


class Stage51CollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.schedule = json.loads((ROOT / "monitoring_schedule.json").read_text(encoding="utf-8"))
        self.audit = json.loads((ROOT / "data" / "stage5_1_source_and_regulation_audit.json").read_text(encoding="utf-8"))

    def test_schedule_has_31_unique_sources_and_honest_interval(self) -> None:
        sources = self.schedule["sources"]
        self.assertEqual(len(sources), 31)
        ids = [s["id"] for s in sources]
        self.assertEqual(len(ids), len(set(ids)), "Duplicate source IDs in monitoring_schedule.json")
        self.assertEqual(self.schedule["github_actions_target_interval_minutes"], 30)
        for s in sources:
            self.assertTrue(s["endpoint"].startswith("https://"), f"Non-HTTPS endpoint: {s['id']}")
            self.assertIn(s["status"], {
                "LIVE_IMPORT_VERIFIED",
                "VERIFIED_PUBLIC_SOURCE",
                "ACCESS_RESTRICTED",
                "TEMPORARILY_UNAVAILABLE",
                "VERIFICATION_REQUIRED",
            })

    def test_stage51_audit_consistency_and_safety_flags(self) -> None:
        self.assertEqual(self.audit["candidate_count"], 11)
        self.assertEqual(self.audit["status_summary"], {
            "VERIFIED_PUBLIC_SOURCE": 7,
            "TEMPORARILY_UNAVAILABLE": 2,
            "ACCESS_RESTRICTED": 2,
        })
        self.assertEqual(len(self.audit["official_regulations"]), 2)
        for reg in self.audit["official_regulations"]:
            self.assertFalse(reg["thresholds_invented"])
            self.assertFalse(reg["medical_records_collected"])

    def test_all_stage51_urls_pass_allowlist(self) -> None:
        for s in self.audit["sources"]:
            self.assertTrue(
                ms.validate_official_url(s["url"]),
                f"Stage 5.1 URL rejected by ALLOWED_HOSTS: {s['url']}",
            )
        self.assertFalse(ms.validate_official_url("https://evil.example.com/fake"))
        self.assertFalse(ms.validate_official_url("http://www.egm.gov.tr/"))

    def test_validate_specialized_record_invariants(self) -> None:
        # Belediye şirketi memur olamaz
        ok, reasons = ms.validate_specialized_record({
            "id": "b1",
            "source_id": "iskur_kurum_disi",
            "employment_classification": "BELEDIYE_SIRKETI_CALISANI",
            "is_civil_servant": True,
        })
        self.assertFalse(ok)
        self.assertTrue(any("civil servant" in r for r in reasons))

        # TYP/İUP kalıcı kamu istihdamı olamaz
        ok, reasons = ms.validate_specialized_record({
            "id": "t1",
            "source_id": "iskur",
            "employment_classification": "TYP_KATILIMCISI",
            "is_permanent_public_employment": True,
        })
        self.assertFalse(ok)
        self.assertTrue(any("permanent" in r for r in reasons))

        # Eksik KPSS bilgisi KPSS'siz sayılamaz
        ok, reasons = ms.validate_specialized_record({
            "id": "k1",
            "source_id": "iskur_kurum_disi",
            "kpss_required": None,
            "is_kpss_free": True,
            "kpss_free_officially_verified": False,
        })
        self.assertFalse(ok)
        self.assertTrue(any("KPSS-free" in r for r in reasons))

        # Tıbbi kayıt/tanı alanı reddedilir
        ok, reasons = ms.validate_specialized_record({
            "id": "m1",
            "source_id": "egm",
            "medical_report": "secret.pdf",
        })
        self.assertFalse(ok)
        self.assertTrue(any("Medical" in r for r in reasons))

        # Geçerli kayıt
        ok, reasons = ms.validate_specialized_record({
            "id": "v1",
            "source_id": "iskur_kurum_disi",
            "employment_classification": "SUREKLI_ISCI",
            "kpss_required": False,
            "is_kpss_free": True,
            "kpss_free_officially_verified": True,
        })
        self.assertTrue(ok, reasons)

    def test_cross_source_dedup_preserves_refs_and_distinct_positions(self) -> None:
        raw = [
            {
                "id": "p1_a",
                "institution": "Örnek Belediye",
                "title": "Büro Personeli",
                "position_key": "POS_01",
                "source_id": "iskur_kurum_disi",
                "source_url": "https://www.iskur.gov.tr/a",
            },
            {
                "id": "p1_b",
                "institution": "Örnek Belediye",
                "title": "Büro Personeli",
                "position_key": "POS_01",
                "source_id": "ilan_gov_tr",
                "source_url": "https://www.ilan.gov.tr/b",
            },
            {
                "id": "p2_a",
                "institution": "Örnek Belediye",
                "title": "Büro Personeli",
                "position_key": "POS_02",
                "source_id": "iskur_kurum_disi",
                "source_url": "https://www.iskur.gov.tr/c",
            },
        ]
        deduped = ms.deduplicate_cross_source_records(raw)
        self.assertEqual(len(deduped), 2)
        pos01 = [d for d in deduped if d["position_key"] == "POS_01"][0]
        self.assertEqual(len(pos01["source_refs"]), 2)
        pos02 = [d for d in deduped if d["position_key"] == "POS_02"][0]
        self.assertEqual(len(pos02["source_refs"]), 1)

    def test_no_pii_in_schedule_or_audit(self) -> None:
        combined = json.dumps(self.schedule, ensure_ascii=False) + json.dumps(self.audit, ensure_ascii=False)
        for forbidden in ["tckn", "kpssScore", "birthDate", "password", "service-account"]:
            self.assertNotIn(forbidden, combined)


if __name__ == "__main__":
    unittest.main()
