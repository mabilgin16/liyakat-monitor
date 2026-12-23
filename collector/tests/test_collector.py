"""Stage 2 collector otomatik testleri (sentetik birim testleri + güvenlik/doğrulama)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from collector.dedup_and_validation import (
    detect_duplicate_announcements,
    detect_duplicate_positions,
    reconcile_qualification_references,
)
from collector.models import ISTANBUL_TZ, ParsedPosition, compute_lifecycle_state
from collector.osym_parser import discover_osym_documents, parse_osym_position_table_pages
from collector.security import (
    safe_local_filename,
    safe_parse_xml,
    validate_official_url,
    validate_pdf_bytes,
)
from collector.storage import CollectorDatabase


class CollectorSecurityAndLogicTest(unittest.TestCase):
    def test_url_validation_blocks_unsafe_and_ssrf(self) -> None:
        self.assertTrue(validate_official_url("https://dokuman.osym.gov.tr/web/2026/12/a.pdf").startswith("https://"))
        for bad in [
            "http://osym.gov.tr/test.pdf",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://127.0.0.1/secret.pdf",
            "https://evil.example.com/a.pdf",
        ]:
            with self.assertRaises(ValueError):
                validate_official_url(bad)

    def test_path_traversal_and_pdf_signature_and_xxe(self) -> None:
        self.assertEqual("passwd", safe_local_filename("../../etc/passwd"))
        with self.assertRaises(ValueError):
            validate_pdf_bytes(b"<html>Not a PDF</html>")
        validate_pdf_bytes(b"%PDF-1.7 sample content")
        with self.assertRaises(ValueError):
            safe_parse_xml('<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><r>&xxe;</r>')
        root = safe_parse_xml("<rss><item>Merhaba Türkçe ğüşiöç</item></rss>")
        self.assertIn("ğüşiöç", root.findtext("item"))

    def test_lifecycle_state_uses_istanbul_tz_and_never_assumes_active_without_deadline(self) -> None:
        ref = datetime(2026, 12, 20, 12, 0, tzinfo=ISTANBUL_TZ)
        self.assertEqual("DATE_UNKNOWN", compute_lifecycle_state(None, None, reference_dt=ref))
        self.assertEqual("CANCELLED", compute_lifecycle_state("2026-12-01", "2026-12-30", is_cancelled=True, reference_dt=ref))
        self.assertEqual("SUPERSEDED", compute_lifecycle_state("2026-12-01", "2026-12-30", is_superseded=True, reference_dt=ref))
        self.assertEqual("UPCOMING", compute_lifecycle_state("2026-12-25", "2026-12-30", reference_dt=ref))
        self.assertEqual("ACTIVE", compute_lifecycle_state("2026-12-17", "2026-12-24", reference_dt=ref))
        self.assertEqual("CLOSED", compute_lifecycle_state("2026-12-01", "2026-12-10", reference_dt=ref))

    def test_osym_document_discovery_is_period_independent(self) -> None:
        html = """
        <a href="https://dokuman.osym.gov.tr/web/2027/07/tablo-1-ortaogretim.pdf">TABLO-1. Ortaöğretim Mezunlarının Tercihleri</a>
        <a href="https://dokuman.osym.gov.tr/web/2027/07/ozel-kosullar.pdf">Özel Koşullar</a>
        <a href="https://dokuman.osym.gov.tr/pdfdokuman/yasakli-ve-izinli-belgeler.pdf">Yasaklı ve İzinli Belgeler</a>
        """
        found = discover_osym_documents(html, "https://osym.gov.tr/kpss-20271", "KPSS-2027/1")
        self.assertEqual(2, len(found))
        self.assertEqual("TABLE_SECONDARY", found[0].doc_type)
        self.assertEqual("SPECIAL_CONDITIONS", found[1].doc_type)

    def test_multiline_and_turkish_position_parsing_and_quarantine(self) -> None:
        page1 = (
            "TERCİH KODU  KURUM KODU  KURUM ADI                                      KADRO TİPİ           UNVANI            İL        İLÇE        TEŞKİLAT  ADET  NİTELİK\n"
            "002010101    76952       ÇEVRE, ŞEHİRCİLİK VE İKLİM DEĞİŞİKLİĞİ         SÖZLEŞMELİ PERSONEL  DESTEK PERSONELİ  ANKARA    MERKEZ      MERKEZ    3     2001 7348\n"
            "                         BAKANLIĞI\n"
            "002010102    76952       ÖRNEK KURUM                                    MEMUR                MÜHENDİS          İSTANBUL  MERKEZ      TAŞRA     0\n"
        )
        positions, quarantined, stats = parse_osym_position_table_pages(
            pages=[page1],
            period_code="TEST",
            education_category="ORTAOGRETIM",
            announcement_id="ann_test",
            source_document_url="https://dokuman.osym.gov.tr/test.pdf",
        )
        self.assertEqual(2, len(positions))
        # Baştaki sıfır korunur
        self.assertEqual("002010101", positions[0].preference_code)
        self.assertIn("2001", positions[0].qualification_codes)
        self.assertIn("ÇEVRE", positions[0].institution_name)
        # Eksik nitelik ve 0 kontenjan sessizce atılmaz, karantinaya alınır
        self.assertEqual("REVIEW_REQUIRED", positions[1].extraction_status)
        self.assertGreaterEqual(len(quarantined), 1)
        self.assertEqual(2, stats["total_rows_seen"])

    def test_duplicate_detection_keeps_distinct_preference_codes(self) -> None:
        base = dict(
            announcement_id="a1", period_code="P1", education_category="LISANS", kurum_kodu="1",
            institution_name="Kurum A", employment_classification="MEMUR", position_title="VHKİ",
            province="ANKARA", district="MERKEZ", organization_class="MERKEZ", vacancy_count=2,
            qualification_codes=["4001"], source_document_url="https://osym.gov.tr/d1.pdf",
            source_page=1, original_row_text="row1", document_revision="1", extraction_status="VERIFIED",
        )
        p1 = ParsedPosition(id="P1:100000001", preference_code="100000001", **base)
        p2 = ParsedPosition(id="P1:100000002", preference_code="100000002", **base)
        p1_dup = ParsedPosition(id="P1:100000001", preference_code="100000001", **base)
        unique, events = detect_duplicate_positions([p1, p2, p1_dup])
        self.assertEqual(2, len(unique))
        self.assertEqual(1, len(events))
        self.assertEqual("MERGED_EXACT", events[0]["action"])

        anns, merges = detect_duplicate_announcements([
            {"id": "1", "official_institution": "Kurum", "title": "Alım", "publication_date_iso": "2026-12-01", "application_deadline_iso": "2026-12-15", "official_announcement_url": "https://osym.gov.tr/1"},
            {"id": "2", "official_institution": "Kurum", "title": "Alım", "publication_date_iso": "2026-12-01", "application_deadline_iso": "2026-12-15", "official_announcement_url": "https://ilan.gov.tr/2"},
        ])
        self.assertEqual(1, len(anns))
        self.assertEqual(2, len(anns[0]["source_references"]))
        self.assertEqual(1, len(merges))

        ref_cnt, unresolved = reconcile_qualification_references([p1], {"2001", "3001"})
        self.assertEqual(1, ref_cnt)
        self.assertEqual(["4001"], unresolved)

    def test_sqlite_storage_and_snapshot_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test.db"
            out_json = Path(td) / "snapshot.json"
            db = CollectorDatabase(db_path)
            db.upsert_announcement({
                "id": "ann_1",
                "source_id": "osym",
                "official_institution": "ÖSYM",
                "title": "Test Dönem",
                "category": "MERKEZI_YERLESTIRME",
                "lifecycle_state": "DATE_UNKNOWN",
                "verification_status": "VERIFIED",
            })
            res = db.export_android_snapshot(out_json, snapshot_version=2)
            db.close()
            self.assertTrue(out_json.exists())
            self.assertTrue(Path(res["gz_path"]).exists())
            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(2, data["snapshotVersion"])
            self.assertEqual(1, data["stats"]["announcements"])

    def test_verification_stage_gating_blocks_eligibility_ready_when_code_missing(self) -> None:
        """SYNTHETIC TEST: Unresolved qualification codes must keep row preserved as REVIEW_REQUIRED."""
        from collector.dedup_and_validation import evaluate_position_verification_stages

        base = dict(
            announcement_id="a1", period_code="P1", education_category="ONLISANS", kurum_kodu="1",
            institution_name="Kurum A", employment_classification="MEMUR", position_title="VHKİ",
            province="ANKARA", district="MERKEZ", organization_class="MERKEZ", vacancy_count=1,
            source_document_url="https://osym.gov.tr/d2.pdf", source_page=3,
            original_row_text="row", document_revision="1", extraction_status="VERIFIED",
        )
        p_ok = ParsedPosition(id="P1:200000001", preference_code="200000001", qualification_codes=["3001"], **base)
        p_missing = ParsedPosition(id="P1:200000002", preference_code="200000002", qualification_codes=["3001", "3999"], **base)
        counts = evaluate_position_verification_stages(
            [p_ok, p_missing],
            known_codes={"3001"},
            guide_rules_verified=True,
        )
        self.assertEqual(2, counts["row_extraction_verified"])
        self.assertEqual(1, counts["requirements_verified"])
        self.assertEqual(1, counts["eligibility_ready"])
        self.assertEqual(1, counts["review_required"])
        self.assertEqual("ELIGIBILITY_READY", p_ok.verification_stage)
        self.assertEqual("REVIEW_REQUIRED", p_missing.verification_stage)
        self.assertEqual(["3999"], p_missing.unresolved_qcodes)

    def test_live_adapter_cleans_ui_noise_and_ignores_old_law_dates(self) -> None:
        """SYNTHETIC TEST: Adapter date/title sanitizers never confuse law citations or future deadlines with pub dates."""
        from collector.live_adapters import _clean_listing_title, _extract_tr_dates_from_text

        self.assertEqual(
            "2026 Yılı Muhasebeci Alım Sınavı Duyurusu",
            _clean_listing_title("02 2026 Yılı Muhasebeci Alım Sınavı Duyurusu , yeni sekmede açılır 2026 Yılı..."),
        )
        pub, dl = _extract_tr_dates_from_text("31.12.2008 tarihli ve 27097 sayılı Resmî Gazete yönetmeliği uyarınca alım.")
        self.assertIsNone(pub)
        self.assertIsNone(dl)
        pub2, dl2 = _extract_tr_dates_from_text("10.12.2026 tarihinde yayımlanan duyuru; son başvuru tarihi 29.12.2026.")
        self.assertEqual("2026-12-10", pub2)
        self.assertEqual("2026-12-29", dl2)
        pub3, dl3 = _extract_tr_dates_from_text("10.12.2026 tarihinde yayımlanan duyuru; son başvuru 29.12.2026 saat 23.59'a kadar.")
        self.assertEqual("2026-12-10", pub3)
        self.assertEqual("2026-12-29T23:59:00+03:00", dl3)

    def test_real_official_osym_pdfs_and_reconciliation(self) -> None:
        """REAL OFFICIAL DOC TEST: Verifies extraction directly against durable archived ÖSYM KPSS-2026/2 PDFs."""
        import hashlib
        from collector.osym_parser import (
            parse_general_guide_pure_pdf,
            parse_qualification_codes_pure_pdf,
        )
        from collector.pure_pdf import PurePdfDocument

        manifest_path = Path("collector/archive/osym_kpss_2026_2/manifest.json")
        rec_path = Path("collector/data/osym_reconciliation.json")
        if not manifest_path.exists() or not rec_path.exists():
            self.skipTest("Durable official ÖSYM archive not present in this environment")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        by_type = {d["doc_type"]: d for d in manifest["documents"]}
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        expected_pages = {
            "GENERAL_GUIDE": 18,
            "TABLE_SECONDARY": 4,
            "TABLE_ASSOCIATE": 26,
            "TABLE_BACHELOR": 55,
            "SPECIAL_CONDITIONS": 5,
            "QUALIFICATION_CODES_SECONDARY": 10,
            "QUALIFICATION_CODES_ASSOCIATE": 19,
            "QUALIFICATION_CODES_BACHELOR": 23,
            "GRADUATION_PROGRAMS_SECONDARY": 10,
            "GRADUATION_PROGRAMS_ASSOCIATE": 14,
            "GRADUATION_PROGRAMS_BACHELOR": 15,
        }
        self.assertEqual(11, manifest["document_count"])
        self.assertEqual(11, rec["documents_fully_parsed"])
        self.assertEqual(0, rec["documents_requiring_review"])
        for doc_item in manifest["documents"]:
            dt = doc_item["doc_type"]
            local_pdf = Path(doc_item["archive_relative_path"])
            self.assertTrue(local_pdf.exists(), f"Missing archived PDF for {dt}: {local_pdf}")
            digest = hashlib.sha256(local_pdf.read_bytes()).hexdigest()
            self.assertEqual(doc_item["sha256"], digest, f"SHA-256 mismatch for {dt}")
            self.assertEqual(expected_pages[dt], doc_item["page_count"], f"Page count mismatch for {dt}")
            self.assertEqual(expected_pages[dt], PurePdfDocument(local_pdf).page_count)

        # Verify associate qualification code 3001 verbatim from durable archived PDF
        asc_pdf = Path(by_type["QUALIFICATION_CODES_ASSOCIATE"]["archive_relative_path"])
        asc_codes, asc_pages = parse_qualification_codes_pure_pdf(
            pdf_path=asc_pdf,
            period_code="KPSS-2026/2",
            education_category="ONLISANS",
            source_document_url=by_type["QUALIFICATION_CODES_ASSOCIATE"]["original_url"],
        )
        self.assertEqual(19, asc_pages)
        q3001 = next(c for c in asc_codes if c.code == "3001")
        self.assertEqual("Herhangi bir önlisans programından mezun olmak.", q3001.description_tr)
        self.assertEqual(1, q3001.source_page)

        # Verify General Guide official window, 23:59 deadline & Section 2.4 (7348)
        guide_pdf = Path(by_type["GENERAL_GUIDE"]["archive_relative_path"])
        guide = parse_general_guide_pure_pdf(
            pdf_path=guide_pdf,
            period_code="KPSS-2026/2",
            source_document_url=by_type["GENERAL_GUIDE"]["original_url"],
        )
        self.assertEqual(18, guide["page_count"])
        self.assertEqual("2026-12-17T00:00:00+03:00", guide["application_start_iso"])
        self.assertEqual("2026-12-24T23:59:59+03:00", guide["application_deadline_iso"])
        rule_ids = {r["rule_id"] for r in guide["qualification_logic_evidence"]}
        self.assertIn("MANDATORY_ALL_SPECIAL_CONDITIONS_AND", rule_ids)
        self.assertIn("ALTERNATIVE_EDUCATION_OR", rule_ids)
        self.assertIn("ASSOCIATE_3001_9006_RULE", rule_ids)

        guide_pages = PurePdfDocument(guide_pdf).extract_pages_text()
        self.assertIn("2.4. DESTEK PERSONELİ (7348)", guide_pages[7])
        self.assertIn("23", guide_pages[1])
        self.assertIn("59", guide_pages[1])

        # Verify zero unresolved codes and 2001 header cleanup
        self.assertEqual(0, rec["unresolved_codes_count"])
        self.assertEqual(62, rec["unresolved_before_count"])
        self.assertEqual(656, rec["affected_positions_before_fix"])
        self.assertEqual(0, rec["affected_positions_after_fix"])
        self.assertEqual(1223, rec["qualification_codes_imported"])
        self.assertEqual(2791, rec["graduation_programs_imported"])
        self.assertTrue(rec["sample_qcodes_2001_3001_4001"]["2001"]["description_tr"].startswith("Ortaöğretim Kurumlarının"))

    def test_stage3_1_semantic_audit_and_7348_and_cycle_detection(self) -> None:
        """Verifies Stage 3.1 semantic audit covers all 1,223 codes, classifies 7348 accurately, and has zero cycles."""
        from audit_stage3_1 import detect_cycles

        audit_path = Path("collector/data/qualification_semantic_audit_v3_1.json")
        if not audit_path.exists():
            self.skipTest("Stage 3.1 semantic audit JSON not generated")
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        self.assertEqual(1223, audit["total_qualification_codes"])
        self.assertEqual(0, len(audit["circular_reference_cycles"]))
        self.assertEqual(0, len(audit["unresolved_cross_references"]))
        c7348 = next(c for c in audit["codes"] if c["code"] == "7348")
        self.assertIn("JOB_DUTY_DESCRIPTION", c7348["semantic_types"])
        self.assertIn("CONDITIONAL_REQUIREMENT", c7348["semantic_types"])
        self.assertEqual(84, audit["code_7348_audit"]["total_positions_referencing_7348"])
        self.assertTrue(audit["deadline_verification"]["end_time_verified"])
        self.assertEqual("23:59", audit["deadline_verification"]["end_time_local"])

        # Synthetic circular reference detection test
        cycles = detect_cycles({"A": ["B"], "B": ["C"], "C": ["A"], "D": []})
        self.assertEqual(1, len(cycles))
        self.assertEqual(["A", "B", "C", "A"], cycles[0])

    def test_stage3_1_monitoring_contract_stale_rollback_and_dedup(self) -> None:
        """Verifies continuous monitoring guards: failed != empty, stale detection, rollback guard, dedup."""
        from datetime import timezone
        from collector.monitoring_contract import (
            ChangeEventType,
            DEFAULT_POLLING_POLICIES,
            SnapshotManifest,
            SourceHealthState,
            build_notification_dedup_key,
            detect_announcement_changes,
            evaluate_source_health,
            validate_incremental_snapshot_update,
        )

        osym = DEFAULT_POLLING_POLICIES["osym"]
        now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(SourceHealthState.HEALTHY, evaluate_source_health(osym, "2026-12-21T11:30:00+00:00", 0, now))
        self.assertEqual(SourceHealthState.STALE, evaluate_source_health(osym, "2026-12-21T09:00:00+00:00", 0, now))
        self.assertEqual(SourceHealthState.DEGRADED, evaluate_source_health(osym, "2026-12-21T11:50:00+00:00", 1, now))
        self.assertEqual(SourceHealthState.FAILED, evaluate_source_health(osym, "2026-12-21T11:50:00+00:00", 3, now))

        prev_snap = SnapshotManifest("3.1", "KPSS-2026/2", 3, "a" * 64, 1822, 3778, "2026-12-21T10:00:00+00:00")
        empty_snap = SnapshotManifest("3.1", "KPSS-2026/2", 4, "b" * 64, 0, 0, "2026-12-21T11:00:00+00:00")
        shrunk_snap = SnapshotManifest("3.1", "KPSS-2026/2", 4, "c" * 64, 500, 1000, "2026-12-21T11:00:00+00:00")
        ok_snap = SnapshotManifest("3.1", "KPSS-2026/2", 4, "d" * 64, 1830, 3800, "2026-12-21T11:00:00+00:00")
        self.assertFalse(validate_incremental_snapshot_update(prev_snap, empty_snap)[0])
        self.assertFalse(validate_incremental_snapshot_update(prev_snap, shrunk_snap)[0])
        self.assertTrue(validate_incremental_snapshot_update(prev_snap, ok_snap)[0])

        events = detect_announcement_changes(
            {"is_cancelled": False, "application_deadline_iso": "2026-12-24", "document_sha256": "x", "revision_number": 1, "catalog_sha256": "c1"},
            {"is_cancelled": False, "application_deadline_iso": "2026-12-26", "document_sha256": "y", "revision_number": 2, "catalog_sha256": "c1"},
        )
        self.assertIn(ChangeEventType.DEADLINE_CHANGED, events)
        self.assertIn(ChangeEventType.CORRECTION_REVISION, events)

        k1 = build_notification_dedup_key("osym", "osym_kpss_2026_2", ChangeEventType.DEADLINE_CHANGED, 2, "abcdef1234567890")
        k2 = build_notification_dedup_key("osym", "osym_kpss_2026_2", ChangeEventType.DEADLINE_CHANGED, 2, "abcdef1234567890")
        k3 = build_notification_dedup_key("osym", "osym_kpss_2026_2", ChangeEventType.DEADLINE_CHANGED, 3, "abcdef1234567890")
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)


if __name__ == "__main__":
    unittest.main()
