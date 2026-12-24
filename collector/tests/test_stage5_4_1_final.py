#!/usr/bin/env python3
"""
Stage 5.4.1 Final Data Quality Hotfix Regression Tests.

Covers:
1. Global cross-namespace campaign deduplication (5 KPSS-2026/2 IDs + generic institutions).
2. Missing/empty campaign IDs repaired safely.
3. Duplicate canonical URLs normalized (www., trailing slash, tracking query params).
4. KPSS-2026/2 official date restoration & deadline boundaries (16:00 info update vs 23:59 submission).
5. Generic info pages (Coast Guard, Diyanet, İŞKUR, YÖK) separated from real recruitments/exams/interviews/results.
6. Unverified active opportunity rejection (missing dates -> REVIEW_REQUIRED, never hardcoded APPLICATION_OPEN).
7. Stale cache resurrection blocked by tombstones.
8. Production pipeline reconciliation inside monitor_service.run_collection_cycle.
9. Missing required artifact files rejected by manifest_verify.
10. Invalid digital signatures rejected & missing OpenSSL handled gracefully with actionable message.
11. Historical archive integrity (10,980 records + SHA-256) & zero SyntaxWarning on verifier.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

COLLECTOR_ROOT = Path(__file__).resolve().parent.parent
if str(COLLECTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_ROOT))

import manifest_verify as mv
import monitor_service as ms
from collector.dedup_and_validation import deduplicate_campaigns_globally, normalize_canonical_url
from collector.universal_classifier import (
    classify_record,
    classify_unresolved_bucket,
    compute_campaign_state,
)
from reconcile_stage5_4_1 import (
    KPSS_2026_2_DATE_EVIDENCE,
    reconcile_snapshot_data,
    sanitize_monitor_state,
)
from verify_artifact_stage5_4_1 import EXPECTED_HISTORICAL_RECORDS, EXPECTED_HISTORICAL_SHA256, verify_artifact


class _FakeHttpResponse:
    def __init__(self, url: str, body: bytes, status: int = 200) -> None:
        self.url = url
        self._body = body
        self.status = status
        self.headers = {"Content-Type": "text/html; charset=utf-8"}

    def read(self, n: int = -1) -> bytes:
        return self._body if n is None or n < 0 else self._body[:n]

    def geturl(self) -> str:
        return self.url

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class Stage541FinalHotfixTests(unittest.TestCase):
    def test_five_kpss_2026_2_duplicate_ids_merge_into_canonical(self) -> None:
        dup_hash = "93142aa5d7a30f5fbd99a54a"
        base_url = "https://www.osym.gov.tr/TR,29999/kpss-20262-tercih-kilavuzu.html"
        anns = [
            {
                "id": f"osym_{dup_hash}",
                "sourceId": "osym",
                "officialInstitution": "ÖSYM",
                "title": "KPSS-2026/2: Bazı Kurum ve Kuruluşların Kadro ve Pozisyonlarına Yerleştirme",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "campaignState": "REVIEW_REQUIRED",
                "officialAnnouncementUrl": base_url + "?utm_source=feed",
                "sourceReferences": [base_url + "?utm_source=feed"],
            },
            {
                "id": f"osym_amendments_{dup_hash}",
                "sourceId": "osym_amendments",
                "officialInstitution": "ÖSYM",
                "title": "KPSS-2026/2: Bazı Kurum ve Kuruluşların Kadro ve Pozisyonlarına Yerleştirme",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "campaignState": "REVIEW_REQUIRED",
                "officialAnnouncementUrl": base_url + "/",
            },
            {
                "id": f"osym_catalog_{dup_hash}",
                "sourceId": "osym_catalog",
                "officialInstitution": "ÖSYM",
                "title": "KPSS-2026/2: Bazı Kurum ve Kuruluşların Kadro ve Pozisyonlarına Yerleştirme",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "campaignState": "REVIEW_REQUIRED",
                "officialAnnouncementUrl": base_url,
            },
            {
                "id": f"osym_historical_results_{dup_hash}",
                "sourceId": "osym_historical_results",
                "officialInstitution": "ÖSYM",
                "title": "KPSS-2026/2: Bazı Kurum ve Kuruluşların Kadro ve Pozisyonlarına Yerleştirme",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "campaignState": "REVIEW_REQUIRED",
                "officialAnnouncementUrl": base_url.replace("www.", ""),
            },
            {
                "id": "osym_kpss_2026_2",
                "sourceId": "osym",
                "officialInstitution": "ÖSYM",
                "title": "KPSS-2026/2 Tercih Kılavuzu (Merkezi Yerleştirme)",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "campaignState": "APPLICATION_OPEN",
                "officialAnnouncementUrl": base_url,
                "sourceReferences": ["https://dokuman.osym.gov.tr/pdfdokuman/2026/KPSS/TERCIH2/genel-bilgiler-60s0z5-16151004.pdf"],
            },
        ]
        positions = [
            {"id": "p_orig_1", "announcementId": "osym_kpss_2026_2", "preferenceCode": "1001", "positionTitle": "Memur"},
            {"id": "p_orig_2", "announcementId": f"osym_catalog_{dup_hash}", "preferenceCode": "1002", "positionTitle": "Mühendis"},
            {"id": "p_dup_1", "announcementId": f"osym_amendments_{dup_hash}", "preferenceCode": "1001", "positionTitle": "Memur"},
        ]

        reconciled, report = reconcile_snapshot_data(
            {"schemaVersion": 1, "snapshotVersion": 5, "announcements": anns, "positions": positions},
            now_iso="2026-12-24T17:45:00+03:00",
            include_verified_campaigns=False,
        )
        self.assertEqual(1, len(reconciled["announcements"]))
        canon = reconciled["announcements"][0]
        self.assertEqual("osym_kpss_2026_2", canon["id"])
        self.assertEqual(4, len(report["campaignIdAliases"]))
        for dup_prefix in ("osym_", "osym_amendments_", "osym_catalog_", "osym_historical_results_"):
            self.assertEqual("osym_kpss_2026_2", report["campaignIdAliases"][f"{dup_prefix}{dup_hash}"])
        self.assertEqual(2, len(reconciled["positions"]))
        self.assertTrue(all(p["announcementId"] == "osym_kpss_2026_2" for p in reconciled["positions"]))
        self.assertEqual(1, report["positionAudit"]["deduplicatedDuplicatePositionsCount"])
        # Both p_orig_2 and p_dup_1 had their announcementId remapped before p_dup_1 was deduplicated
        self.assertEqual(2, report["positionAudit"]["remappedAnnouncementIdCount"])
        self.assertIn("https://dokuman.osym.gov.tr/pdfdokuman/2026/KPSS/TERCIH2/genel-bilgiler-60s0z5-16151004.pdf", canon["sourceReferences"])

    def test_generic_cross_namespace_dedup_and_missing_id_repair(self) -> None:
        anns = [
            {
                "id": "",
                "sourceId": "sbb_kamuilan",
                "officialInstitution": "T.C. Sağlık Bakanlığı",
                "title": "2026 Yılı 120 Sözleşmeli Bilişim Uzmanı Alımı",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "officialAnnouncementUrl": "https://www.saglik.gov.tr/duyuru/120-uzman/?utm_medium=social&ref=1",
                "applicationStartDateIso": "2026-12-10",
                "applicationDeadlineIso": "2026-12-30",
            },
            {
                "id": "kariyer_120_uzman",
                "sourceId": "kariyer_kapisi",
                "officialInstitution": "T.C. Sağlık Bakanlığı",
                "title": "2026 Yılı 120 Sözleşmeli Bilişim Uzmanı Alımı",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "officialAnnouncementUrl": "https://saglik.gov.tr/duyuru/120-uzman",
                "applicationStartDateIso": "2026-12-10",
                "applicationDeadlineIso": "2026-12-30",
            },
        ]
        deduped_anns, _, aliases, merges, _ = deduplicate_campaigns_globally(anns, [])
        self.assertEqual(1, len(deduped_anns))
        self.assertTrue(deduped_anns[0]["id"])
        self.assertEqual(1, len(merges))
        self.assertEqual(1, len(aliases))
        self.assertEqual(
            normalize_canonical_url("https://www.saglik.gov.tr/duyuru/120-uzman/?utm_medium=social&ref=1"),
            normalize_canonical_url("https://saglik.gov.tr/duyuru/120-uzman/"),
        )

    def test_kpss_2026_2_deadline_boundaries_and_separate_info_update_deadline(self) -> None:
        start = KPSS_2026_2_DATE_EVIDENCE["applicationStartDateIso"]
        end = KPSS_2026_2_DATE_EVIDENCE["applicationDeadlineIso"]
        self.assertEqual("2026-12-17T00:00:00+03:00", start)
        self.assertEqual("2026-12-24T23:59:59+03:00", end)
        self.assertEqual("2026-12-24T16:00:00+03:00", KPSS_2026_2_DATE_EVIDENCE["candidateInfoUpdateDeadlineIso"])

        self.assertEqual("UPCOMING", compute_campaign_state(start, end, now_iso="2026-12-16T23:59:59+03:00"))
        self.assertEqual("APPLICATION_OPEN", compute_campaign_state(start, end, now_iso="2026-12-17T00:00:00+03:00"))
        # After 16:00 info update deadline, preference submission is STILL open until 23:59:59!
        self.assertEqual("APPLICATION_OPEN", compute_campaign_state(start, end, now_iso="2026-12-24T16:01:00+03:00"))
        self.assertEqual("APPLICATION_OPEN", compute_campaign_state(start, end, now_iso="2026-12-24T23:59:59+03:00"))
        self.assertEqual("APPLICATION_CLOSED", compute_campaign_state(start, end, now_iso="2026-12-25T00:00:00+03:00"))

        # Even if a stale record carries explicit APPLICATION_OPEN after the deadline, dynamic state wins!
        self.assertEqual(
            "APPLICATION_CLOSED",
            compute_campaign_state(start, end, now_iso="2026-12-25T09:00:00+03:00", explicit_state="APPLICATION_OPEN"),
        )

    def test_generic_info_pages_excluded_and_unresolved_buckets_classified(self) -> None:
        cg_portal = classify_record(
            title="Personel Temini Hakkında Genel Bilgi",
            institution="Sahil Güvenlik Komutanlığı",
            source_id="sg",
        )
        self.assertTrue(cg_portal["isExcludedNonRecruitment"])
        self.assertEqual("GENERAL_INFORMATION", cg_portal["announcementEvent"])

        diyanet_faq = classify_record(
            title="Sürekli İşçi Alımı Hakkında Genel Bilgi",
            institution="Diyanet İşleri Başkanlığı",
            source_id="diyanet",
        )
        self.assertTrue(diyanet_faq["isExcludedNonRecruitment"])

        # Legitimate exam / interview / result events MUST NOT be deleted
        yok_result = classify_record(
            title="2026 Akademik Personel Yerleştirme Sonuçları",
            institution="YÖK",
            source_id="yok",
        )
        self.assertFalse(yok_result["isExcludedNonRecruitment"])
        self.assertEqual("FINAL_PLACEMENT_RESULT", yok_result["announcementEvent"])

        bucket_perm, _ = classify_unresolved_bucket(
            "Sürekli Açık Başvuru İlanları",
            "https://esube.iskur.gov.tr/Istihdam/AcikIsIlanAra.aspx",
            "ORIGINAL_RECRUITMENT",
            "PUBLIC_PERMANENT_WORKER",
        )
        self.assertEqual("PERMANENT_RECRUITMENT_INFO_PAGE", bucket_perm)

        bucket_exam, _ = classify_unresolved_bucket(
            "Sözlü Sınav Takvimi",
            "https://www.diyanet.gov.tr/tr-TR/duyuru/1",
            "EXAMINATION_ANNOUNCEMENT",
            "CIVIL_SERVANT",
        )
        self.assertEqual("EXAMINATION_OR_INTERVIEW_ANNOUNCEMENT", bucket_exam)

    def test_unverified_active_opportunity_rejected_never_forced_open(self) -> None:
        cls = classify_record(
            title="Kurum Sözleşmeli Personel Alımı",
            institution="Diyanet İşleri Başkanlığı",
            source_id="diyanet",
            app_start=None,
            app_end=None,
            explicit_campaign_state="APPLICATION_OPEN",
        )
        self.assertEqual("REVIEW_REQUIRED", cls["campaignState"])

        reconciled, _ = reconcile_snapshot_data(
            {
                "schemaVersion": 1,
                "snapshotVersion": 5,
                "announcements": [{
                    "id": "diyanet_no_dates_active",
                    "sourceId": "diyanet",
                    "officialInstitution": "Diyanet İşleri Başkanlığı",
                    "title": "2026 Yılı Sözleşmeli Personel Alımı",
                    "announcementEvent": "ORIGINAL_RECRUITMENT",
                    "campaignState": "APPLICATION_OPEN",
                    "lifecycleState": "ACTIVE",
                    "officialAnnouncementUrl": "https://www.diyanet.gov.tr/tr-TR/Kurumsal/Detay/999",
                }],
                "positions": [],
            },
            now_iso="2026-12-24T17:45:00+03:00",
            include_verified_campaigns=False,
        )
        ann = reconciled["announcements"][0]
        self.assertEqual("REVIEW_REQUIRED", ann["campaignState"])
        self.assertEqual("DATE_UNKNOWN", ann["lifecycleState"])

    def test_stale_cache_resurrection_blocked_by_tombstones(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "monitor_state.json"
            state_path.write_text(json.dumps({
                "cached_announcements": {
                    "stale_invalid_1": {"id": "stale_invalid_1"},
                    "osym_93142aa5d7a30f5fbd99a54a": {"id": "osym_93142aa5d7a30f5fbd99a54a"},
                },
                "excluded_invalid_ids": [],
            }), encoding="utf-8")

            cleaned = sanitize_monitor_state(
                state_path,
                removed_ids={"stale_invalid_1"},
                alias_map={"osym_93142aa5d7a30f5fbd99a54a": "osym_kpss_2026_2"},
            )
            self.assertGreaterEqual(cleaned, 2)
            st = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual({}, st["cached_announcements"])
            self.assertIn("stale_invalid_1", st["excluded_invalid_ids"])

            reconciled, rep = reconcile_snapshot_data(
                {
                    "schemaVersion": 1,
                    "snapshotVersion": 5,
                    "announcements": [{
                        "id": "stale_invalid_1",
                        "sourceId": "diyanet",
                        "officialInstitution": "Diyanet",
                        "title": "2026 Sözleşmeli Personel Alımı",
                        "officialAnnouncementUrl": "https://www.diyanet.gov.tr/detay/1",
                    }],
                    "positions": [],
                },
                now_iso="2026-12-24T17:45:00+03:00",
                excluded_tombstones=set(st["excluded_invalid_ids"]),
                include_verified_campaigns=False,
            )
            self.assertEqual(0, len(reconciled["announcements"]))
            self.assertEqual("TOMBSTONED_STALE_RECORD", rep["removedInvalidRecords"][0]["reason"])

    def test_monitor_service_runs_reconciliation_and_blocks_tombstoned_resurrection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            schedule = t / "schedule.json"
            state = t / "state.json"
            base = t / "base.json.gz"
            out = t / "latest.json.gz"
            lock = t / "run.lock"
            summary = t / "summary.json"

            with gzip.open(base, "wt", encoding="utf-8") as f:
                json.dump({
                    "schemaVersion": 1,
                    "snapshotVersion": 5,
                    "generatedAtIso": "2026-12-24T10:00:00+03:00",
                    "announcements": [
                        {
                            "id": "osym_kpss_2026_2",
                            "sourceId": "osym",
                            "officialInstitution": "ÖSYM",
                            "title": "KPSS-2026/2 Tercih Kılavuzu",
                            "announcementEvent": "ORIGINAL_RECRUITMENT",
                            "campaignState": "REVIEW_REQUIRED",
                            "officialAnnouncementUrl": "https://www.osym.gov.tr/TR,29999/kpss-20262.html",
                        },
                    ],
                    "positions": [
                        {
                            "id": "osym_kpss_2026_2_p1",
                            "announcementId": "osym_kpss_2026_2",
                            "positionTitle": "Memur",
                            "vacancyCount": 5,
                            "kpssStatus": "KPSS_REQUIRED",
                        }
                    ],
                }, f)

            state.write_text(json.dumps({
                "sources": {},
                "excluded_invalid_ids": ["cte_old_funeral_99"],
            }), encoding="utf-8")
            schedule.write_text(json.dumps({
                "sources": [
                    {"id": "osym", "endpoint": "https://www.osym.gov.tr/", "target_interval_minutes": 30, "stale_after_minutes": 120},
                    {"id": "osym_amendments", "endpoint": "https://www.osym.gov.tr/", "target_interval_minutes": 30, "stale_after_minutes": 120},
                ]
            }), encoding="utf-8")

            def fake_opener(req, timeout=25):
                return _FakeHttpResponse(req.full_url, b"<html>ok</html>", 200)

            def fake_adapter(source_id: str, **kwargs):
                return {
                    "source_id": source_id,
                    "status": "VERIFIED_PUBLIC_SOURCE",
                    "announcements": [
                        {
                            "id": "cte_old_funeral_99",
                            "source_id": "osym",
                            "official_institution": "ÖSYM",
                            "title": "2026 Personel Alımı",
                            "official_announcement_url": "https://www.osym.gov.tr/stale-99",
                        },
                        {
                            "id": "osym_93142aa5d7a30f5fbd99a54a",
                            "source_id": "osym",
                            "official_institution": "ÖSYM",
                            "title": "KPSS-2026/2 Tercih Kılavuzu",
                            "official_announcement_url": "https://www.osym.gov.tr/TR,29999/kpss-20262.html?utm_source=dup",
                        },
                    ],
                    "positions": [],
                    "filtered_out": {},
                }

            res = ms.run_collection_cycle(
                schedule_path=schedule,
                state_path=state,
                baseline_snapshot_gz=base,
                output_snapshot_gz=out,
                lock_path=lock,
                summary_path=summary,
                opener=fake_opener,
                adapter_runner=fake_adapter,
                force=True,
                polite_delay_s=0.0,
                reconcile_include_verified=False,
            )
            self.assertTrue(res["reconciliation_summary"]["applied"])
            self.assertEqual(1, res["fetch_conditional_calls"])  # osym_amendments duplicate endpoint skipped!
            self.assertEqual(1, res["announcements_total"])
            with gzip.open(out, "rt", encoding="utf-8") as f:
                snap = json.load(f)
            self.assertEqual("osym_kpss_2026_2", snap["announcements"][0]["id"])
            self.assertEqual("2026-12-24T23:59:59+03:00", snap["announcements"][0]["applicationDeadlineIso"])
            self.assertEqual("2026-12-24T16:00:00+03:00", snap["announcements"][0]["candidateInfoUpdateDeadlineIso"])

    def test_missing_required_files_and_invalid_signature_and_missing_openssl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            manifest = {
                "schemaVersion": 1,
                "snapshotVersion": 5,
                "repository": mv.APPROVED_REPOSITORY,
                "snapshotSha256": "0" * 64,
                "snapshotSizeBytes": 123,
                "fullSnapshotUrl": "https://github.com/mabilgin16/liyakat-monitor/releases/download/v5/liyakat_snapshot_v5.json.gz",
                "historicalAssetUrl": "https://github.com/mabilgin16/liyakat-monitor/releases/download/v5/liyakat_historical_v5.json.gzbin",
                "historicalSha256": EXPECTED_HISTORICAL_SHA256,
                "privacyGuarantee": "PUBLIC_RECRUITMENT_DATA_ONLY_NO_PII",
            }
            m_path = t / "manifest.json"
            m_path.write_text(json.dumps(manifest), encoding="utf-8")
            ok, errs = mv.verify_manifest_file(m_path, dist_dir=t, require_files=True)
            self.assertFalse(ok)
            self.assertTrue(any("liyakat_snapshot_v5.json.gz" in e for e in errs))
            self.assertTrue(any("liyakat_historical_v5.json.gzbin" in e for e in errs))

            # Missing OpenSSL produces actionable error message (no unhandled FileNotFoundError crash)
            signed_dummy = dict(manifest)
            signed_dummy["signature"] = {
                "algorithm": mv.SIGNATURE_ALGORITHM,
                "keyId": "test",
                "signedPayloadSha256": mv.sha256_bytes(mv.canonical_manifest_payload_bytes(manifest)),
                "valueBase64": "AAAA",
            }
            with mock.patch.object(mv, "find_openssl_executable", return_value=None):
                sig_ok, sig_errs = mv.verify_manifest_signature_ecdsa_p256(signed_dummy, "-----BEGIN PUBLIC KEY-----\nDUMMY\n-----END PUBLIC KEY-----")
            self.assertFalse(sig_ok)
            self.assertTrue(any("OpenSSL" in e and "PATH" in e for e in sig_errs))

    def test_historical_archive_10980_integrity_and_zero_syntax_warnings(self) -> None:
        hist_path = COLLECTOR_ROOT / "data" / "liyakat_historical_v5.json.gzbin"
        self.assertTrue(hist_path.exists())
        actual_sha = hashlib.sha256(hist_path.read_bytes()).hexdigest()
        self.assertEqual(EXPECTED_HISTORICAL_SHA256, actual_sha)
        with gzip.open(hist_path, "rt", encoding="utf-8") as f:
            hist_json = json.load(f)
        self.assertEqual(EXPECTED_HISTORICAL_RECORDS, len(hist_json["results"]))

        # Verify zero SyntaxWarning when compiling verify_artifact_stage5_4_1.py
        proc = subprocess.run(
            [sys.executable, "-W", "error::SyntaxWarning", "-m", "py_compile", str(COLLECTOR_ROOT / "verify_artifact_stage5_4_1.py")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(0, proc.returncode, msg=proc.stderr)


    def test_osym_kpss_2026_2_sets_consistent_verified_timestamp_not_now_iso(self) -> None:
        reconciled, report = reconcile_snapshot_data(
            {
                "schemaVersion": 1,
                "snapshotVersion": 5,
                "announcements": [{
                    "id": "osym_kpss_2026_2",
                    "sourceId": "osym",
                    "officialInstitution": "ÖSYM",
                    "title": "KPSS-2026/2 Tercih Kılavuzu",
                    "announcementEvent": "ORIGINAL_RECRUITMENT",
                    "campaignState": "APPLICATION_OPEN",
                    "officialAnnouncementUrl": "https://www.osym.gov.tr/TR,29999/kpss-20262.html",
                    # Intentionally missing top-level lastVerifiedIso like the Run #2 V5 artifact
                }],
                "positions": [],
            },
            now_iso="2026-12-24T20:15:00+03:00",
            include_verified_campaigns=False,
        )
        ann = reconciled["announcements"][0]
        expected_ts = KPSS_2026_2_DATE_EVIDENCE["verifiedAtIso"]
        self.assertEqual(expected_ts, ann["lastVerifiedIso"])
        self.assertEqual(expected_ts, ann["officialEvidence"]["verificationTimestampIso"])
        self.assertNotEqual("2026-12-24T20:15:00+03:00", ann["lastVerifiedIso"])
        self.assertTrue(ann["deadlineTimeVerified"])
        self.assertEqual(expected_ts, report["activeOpportunityEvidence"][0]["lastVerifiedIso"])

    def test_cross_namespace_merge_preserves_genuine_evidence_and_never_fabricates_ts(self) -> None:
        genuine_ts = "2026-12-23T11:30:00+03:00"
        anns = [
            {
                "id": "osym_kpss_2026_2",
                "sourceId": "osym",
                "officialInstitution": "ÖSYM",
                "title": "KPSS-2026/2 Tercih Kılavuzu",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "officialAnnouncementUrl": "https://www.osym.gov.tr/TR,29999/kpss-20262.html",
                # Winner lacks lastVerifiedIso and officialEvidence
            },
            {
                "id": "osym_catalog_93142aa5d7a30f5fbd99a54a",
                "sourceId": "osym_catalog",
                "officialInstitution": "ÖSYM",
                "title": "KPSS-2026/2 Tercih Kılavuzu",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "officialAnnouncementUrl": "https://www.osym.gov.tr/TR,29999/kpss-20262.html?utm_source=cat",
                "lastVerifiedIso": genuine_ts,
                "officialEvidence": {
                    "officialAnnouncementUrl": "https://www.osym.gov.tr/TR,29999/kpss-20262.html",
                    "verificationTimestampIso": genuine_ts,
                },
            },
        ]
        deduped, _, _, _, _ = deduplicate_campaigns_globally(anns, [])
        self.assertEqual(1, len(deduped))
        self.assertEqual(genuine_ts, deduped[0]["lastVerifiedIso"])
        self.assertEqual(genuine_ts, deduped[0]["officialEvidence"]["verificationTimestampIso"])

        # When ALL merged records lack a timestamp, merger MUST NOT fabricate one
        no_ts_anns = [
            {
                "id": "inst_a",
                "sourceId": "sbb_kamuilan",
                "officialInstitution": "Test Kurum",
                "title": "2026 Personel Alımı",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "officialAnnouncementUrl": "https://example.gov.tr/ilan/1",
            },
            {
                "id": "inst_b",
                "sourceId": "kariyer_kapisi",
                "officialInstitution": "Test Kurum",
                "title": "2026 Personel Alımı",
                "announcementEvent": "ORIGINAL_RECRUITMENT",
                "officialAnnouncementUrl": "https://example.gov.tr/ilan/1?ref=kk",
            },
        ]
        deduped_no_ts, _, _, _, _ = deduplicate_campaigns_globally(no_ts_anns, [])
        self.assertEqual(1, len(deduped_no_ts))
        self.assertFalse(deduped_no_ts[0].get("lastVerifiedIso"))

    def test_verifier_strictly_rejects_missing_or_mismatched_timestamps_and_dishonest_deadlines(self) -> None:
        from verify_artifact_stage5_4_1 import _run_regression_checks

        def _check_evidence(ann: dict) -> dict:
            snap = {"announcements": [ann], "positions": []}
            checks = _run_regression_checks(
                reconciled=snap,
                reconciled_second_pass=snap,
                rep_first={"totalUniqueCampaignQuota": 0, "reconciledAtIso": "2026-12-24T18:00:00+03:00", "positionAudit": {}},
                rep_second={"totalUniqueCampaignQuota": 0},
                safety_report={"crcOk": True, "rejectedMembers": [], "secretHits": []},
                hist_result={"passed": True},
                manifest_check={"passed": True, "present": False, "authenticityMode": "NONE"},
                sha_before="a" * 64,
                sha_after="a" * 64,
            )
            return next(c for c in checks if c["id"] == "active_opportunities_have_official_evidence")

        base_ann = {
            "id": "test_open_1",
            "announcementEvent": "ORIGINAL_RECRUITMENT",
            "campaignState": "APPLICATION_OPEN",
            "verificationStatus": "OFFICIAL_PDF_VERIFIED",
            "officialAnnouncementUrl": "https://www.osym.gov.tr/TR,29999/kpss-20262.html",
            "applicationStartDateIso": "2026-12-17T00:00:00+03:00",
            "applicationDeadlineIso": "2026-12-24T23:59:59+03:00",
            "deadlineTimeVerified": True,
            "lastVerifiedIso": "2026-12-24T17:46:44+03:00",
            "officialEvidence": {
                "verificationTimestampIso": "2026-12-24T17:46:44+03:00",
                "applicationDates": {"start": "2026-12-17T00:00:00+03:00", "end": "2026-12-24T23:59:59+03:00", "deadlineTimeVerified": True},
            },
        }
        self.assertTrue(_check_evidence(base_ann)["passed"])

        # Missing top-level lastVerifiedIso even when nested exists -> MUST FAIL
        missing_top = dict(base_ann)
        missing_top.pop("lastVerifiedIso")
        c_top = _check_evidence(missing_top)
        self.assertFalse(c_top["passed"])
        self.assertFalse(c_top["actual"][0]["hasVerifiedTimestamp"])

        # Missing nested verificationTimestampIso -> MUST FAIL
        missing_nested = dict(base_ann, officialEvidence={"guidePdfUrl": "https://www.osym.gov.tr/a.pdf"})
        c_nested = _check_evidence(missing_nested)
        self.assertFalse(c_nested["passed"])
        self.assertFalse(c_nested["actual"][0]["hasEvidenceTimestamp"])

        # Mismatched timestamps -> MUST FAIL
        mismatch = dict(base_ann, lastVerifiedIso="2026-12-23T09:00:00+03:00")
        c_mismatch = _check_evidence(mismatch)
        self.assertFalse(c_mismatch["passed"])
        self.assertFalse(c_mismatch["actual"][0]["timestampsConsistent"])

        # Unknown deadline time (bare date) marked deadlineTimeVerified=True -> MUST FAIL
        bare_deadline_lying = dict(base_ann, applicationDeadlineIso="2026-12-28", deadlineTimeVerified=True)
        c_bare = _check_evidence(bare_deadline_lying)
        self.assertFalse(c_bare["passed"])
        self.assertFalse(c_bare["actual"][0]["deadlineTimeHonest"])

        # Bare date honestly marked deadlineTimeVerified=False -> PASSES
        bare_honest = dict(
            base_ann,
            applicationDeadlineIso="2026-12-28",
            deadlineTimeVerified=False,
            officialEvidence={
                "verificationTimestampIso": "2026-12-24T17:46:44+03:00",
                "applicationDates": {"start": "2026-12-22", "end": "2026-12-28", "deadlineTimeVerified": False},
            },
        )
        self.assertTrue(_check_evidence(bare_honest)["passed"])

    def test_bare_date_deadline_forced_unverified_and_unresolved_excluded_from_active(self) -> None:
        reconciled, report = reconcile_snapshot_data(
            {
                "schemaVersion": 1,
                "snapshotVersion": 5,
                "announcements": [
                    {
                        "id": "kurum_bare_deadline",
                        "sourceId": "saglik",
                        "officialInstitution": "Test Kurum",
                        "title": "2026 Yılı 10 Memur Alımı",
                        "announcementEvent": "ORIGINAL_RECRUITMENT",
                        "campaignState": "APPLICATION_OPEN",
                        "applicationStartDateIso": "2026-12-20",
                        "applicationDeadlineIso": "2026-12-30",
                        "deadlineTimeVerified": True,
                        "officialAnnouncementUrl": "https://www.saglik.gov.tr/duyuru/10-memur",
                        "lastVerifiedIso": "2026-12-24T12:00:00+03:00",
                        "officialEvidence": {
                            "verificationTimestampIso": "2026-12-24T12:00:00+03:00",
                            "applicationDates": {"start": "2026-12-20", "end": "2026-12-30", "deadlineTimeVerified": True},
                        },
                    },
                    {
                        "id": "unresolved_item",
                        "sourceId": "diyanet",
                        "officialInstitution": "Diyanet İşleri Başkanlığı",
                        "title": "2026 Sözleşmeli Personel Alımı",
                        "announcementEvent": "ORIGINAL_RECRUITMENT",
                        "verificationStatus": "REVIEW_REQUIRED",
                        "officialAnnouncementUrl": "https://www.diyanet.gov.tr/detay/77",
                    },
                ],
                "positions": [],
            },
            now_iso="2026-12-24T17:45:00+03:00",
            include_verified_campaigns=False,
        )
        bare_ann = next(a for a in reconciled["announcements"] if a["id"] == "kurum_bare_deadline")
        self.assertFalse(bare_ann["deadlineTimeVerified"])
        self.assertFalse(bare_ann["officialEvidence"]["applicationDates"]["deadlineTimeVerified"])
        active_ids = [x["id"] for x in report["activeOpportunityEvidence"]]
        self.assertNotIn("unresolved_item", active_ids)


if __name__ == "__main__":
    unittest.main()
