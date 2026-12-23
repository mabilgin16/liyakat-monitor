#!/usr/bin/env python3
"""Stage 5 unit tests for monitoring, conditional fetch, quarantine gate, manifest & 7302/7303/7304 audit."""
from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path

import monitor_service as ms
import publish_snapshot as ps


class _FakeResp:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *_: object) -> None:
        return None


class Stage5MonitorTests(unittest.TestCase):

    def test_period_independent_osym_discovery(self) -> None:
        html = """
        <a href="/x">KPSS-2026/2 Tercih Kılavuzu</a>
        <a href="/y">KPSS-2027/1 Yerleştirme</a>
        <a href="/z">kpss 2025/2 Sonuçları</a>
        """
        discovered = ms.discover_osym_periods_from_html(html)
        self.assertEqual(discovered, ["KPSS-2027/1", "KPSS-2026/2", "KPSS-2025/2"])

    def test_url_allowlist_blocks_ssrf_and_http(self) -> None:
        self.assertTrue(ms.validate_official_url("https://dokuman.osym.gov.tr/test.pdf"))
        self.assertTrue(ms.validate_official_url("https://www.iskur.gov.tr/duyurular/"))
        self.assertFalse(ms.validate_official_url("http://osym.gov.tr/insecure"))
        self.assertFalse(ms.validate_official_url("https://evil.example.com/osym.gov.tr"))
        self.assertFalse(ms.validate_official_url("http://169.254.169.254/latest/meta-data/"))

    def test_conditional_fetch_handles_304_403_404_429_500_empty_and_oversized(self) -> None:
        # 304 Not Modified via status
        r304 = ms.fetch_conditional(
            "osym", "https://osym.gov.tr/kpss", prev_etag='"e1"',
            opener=lambda req, timeout=20: _FakeResp(304, b"", {"ETag": '"e1"'}),
            sleep_fn=lambda _: None,
        )
        self.assertTrue(r304.not_modified)
        self.assertEqual(r304.status_code, 304)

        # 403 -> ACCESS_RESTRICTED without retries
        r403 = ms.fetch_conditional(
            "sbb", "https://kamuilan.sbb.gov.tr/",
            opener=lambda req, timeout=20: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)),
            sleep_fn=lambda _: None,
        )
        self.assertEqual(r403.health_status, "ACCESS_RESTRICTED")
        self.assertEqual(r403.attempts, 1)

        # 404 -> TEMPORARILY_UNAVAILABLE without retries
        r404 = ms.fetch_conditional(
            "osym", "https://osym.gov.tr/missing",
            opener=lambda req, timeout=20: (_ for _ in ()).throw(urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)),
            sleep_fn=lambda _: None,
        )
        self.assertEqual(r404.health_status, "TEMPORARILY_UNAVAILABLE")
        self.assertEqual(r404.attempts, 1)

        # 429/500 retry then fail preserved
        calls = {"n": 0}
        def _fail_500(req, timeout=20):
            calls["n"] += 1
            raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, None)
        r500 = ms.fetch_conditional("osym", "https://osym.gov.tr/err", max_attempts=3, opener=_fail_500, sleep_fn=lambda _: None)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(r500.health_status, "TEMPORARILY_UNAVAILABLE")

        # Empty body
        rempty = ms.fetch_conditional(
            "osym", "https://osym.gov.tr/empty",
            opener=lambda req, timeout=20: _FakeResp(200, b""),
            sleep_fn=lambda _: None,
        )
        self.assertEqual(rempty.health_status, "TEMPORARILY_UNAVAILABLE")

        # Oversized body
        rover = ms.fetch_conditional(
            "osym", "https://osym.gov.tr/big", max_bytes=10,
            opener=lambda req, timeout=20: _FakeResp(200, b"x" * 20),
            sleep_fn=lambda _: None,
        )
        self.assertEqual(rover.health_status, "PARSING_ERROR")

    def test_change_detection_all_types(self) -> None:
        prev = {
            "announcements": [
                {"id": "a1", "sourceId": "osym", "title": "KPSS", "applicationDeadlineIso": "2026-12-24", "isCancelled": False},
                {"id": "a2", "sourceId": "iskur", "title": "İşçi", "applicationDeadlineIso": "2026-12-20", "isCancelled": False},
            ],
            "positions": [
                {"id": "p1", "announcementId": "a1", "positionCode": "1", "positionTitle": "Şoför", "vacancyCount": 2, "qualificationCodes": ["3001", "6514"]},
            ],
        }
        nxt = {
            "announcements": [
                {"id": "a1", "sourceId": "osym", "title": "KPSS", "applicationDeadlineIso": "2026-12-30", "isCancelled": False},
                {"id": "a2", "sourceId": "iskur", "title": "İşçi", "applicationDeadlineIso": "2026-12-20", "isCancelled": True},
                {"id": "a3", "sourceId": "saglik", "title": "Sağlık", "applicationDeadlineIso": "2027-01-10", "isCancelled": False},
            ],
            "positions": [
                {"id": "p1", "announcementId": "a1", "positionCode": "1", "positionTitle": "Şoför", "vacancyCount": 5, "qualificationCodes": ["3001", "6514", "7302"]},
                {"id": "p2", "announcementId": "a3", "positionCode": "2", "positionTitle": "Hemşire", "vacancyCount": 10, "qualificationCodes": ["4001"]},
            ],
        }
        events = ms.detect_snapshot_changes(prev, nxt, detected_at_utc="2026-12-22T00:00:00Z")
        kinds = {e.change_type for e in events}
        self.assertTrue({
            "DEADLINE_EXTENSION", "CANCELLED", "NEW_ANNOUNCEMENT",
            "VACANCY_CHANGE", "QUALIFICATION_CHANGE", "NEW_POSITION",
        }.issubset(kinds))

    def test_quarantine_gate_blocks_empty_drop_and_duplicates(self) -> None:
        ok, reasons = ms.validate_snapshot_for_publication({"announcements": [], "positions": []})
        self.assertFalse(ok)
        self.assertTrue(any("empty" in r.lower() for r in reasons))

        prev = {"announcements": [{"id": "a"}], "positions": [{"id": f"p{i}"} for i in range(200)]}
        dropped = {"announcements": [{"id": "a"}], "positions": [{"id": f"p{i}"} for i in range(50)]}
        ok2, r2 = ms.validate_snapshot_for_publication(dropped, prev)
        self.assertFalse(ok2)
        self.assertTrue(any("drop" in r.lower() for r in r2))

        dups = {"announcements": [{"id": "a"}], "positions": [{"id": "p1"}, {"id": "p1"}]}
        ok3, r3 = ms.validate_snapshot_for_publication(dups)
        self.assertFalse(ok3)
        self.assertTrue(any("duplicate" in r.lower() for r in r3))

    def test_execution_lock_blocks_overlapping_runs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "test.lock"
            with ms.ExecutionLock(lock_path):
                with self.assertRaises(RuntimeError):
                    with ms.ExecutionLock(lock_path):
                        pass

    def test_structured_log_strips_pii_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orig = ms.LOG_PATH
            try:
                ms.LOG_PATH = Path(td) / "events.jsonl"
                ms.append_structured_log({
                    "event": "sync",
                    "tckn": "12345678901",
                    "kpss_score": 88.5,
                    "birth_date": "1999-01-01",
                    "token": "secret",
                    "source_id": "osym",
                })
                raw = ms.LOG_PATH.read_text(encoding="utf-8")
                self.assertNotIn("12345678901", raw)
                self.assertNotIn("88.5", raw)
                self.assertNotIn("secret", raw)
                self.assertIn("osym", raw)
            finally:
                ms.LOG_PATH = orig

    def test_manifest_builder_creates_rollback_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dist = Path(td) / "dist"
            m1 = ps.build_publication_manifest(dist_dir=dist, snapshot_version=3)
            self.assertEqual(m1["snapshotVersion"], 3)
            self.assertEqual(len(m1["snapshotSha256"]), 64)
            self.assertTrue((dist / "health.json").exists())
            self.assertFalse((dist / "manifest.previous.json").exists())

            m2 = ps.build_publication_manifest(dist_dir=dist, snapshot_version=4)
            self.assertEqual(m2["snapshotVersion"], 4)
            self.assertTrue((dist / "manifest.previous.json").exists())
            prev = json.loads((dist / "manifest.previous.json").read_text(encoding="utf-8"))
            self.assertEqual(prev["snapshotVersion"], 3)

    def test_stage5_active_coverage_audit_file_consistency(self) -> None:
        audit_path = Path(__file__).resolve().parent.parent / "data" / "stage5_active_coverage_audit.json"
        self.assertTrue(audit_path.exists())
        data = json.loads(audit_path.read_text(encoding="utf-8"))
        self.assertEqual(data["baseline_stage4_1"]["active_codes_total"], 240)
        self.assertEqual(data["stage5_updated_distribution"]["executable_verified"], 196)
        self.assertEqual(data["stage5_updated_distribution"]["partially_executable"], 4)
        self.assertEqual(data["stage5_updated_distribution"]["manual_review_required"], 40)
        self.assertEqual(data["code_7302_audit"]["status"], "EXECUTABLE_VERIFIED")
        self.assertFalse(data["code_7302_audit"]["hidden_health_or_age_conditions"])
        self.assertEqual(data["code_7303_audit"]["status"], "PARTIALLY_EXECUTABLE")
        self.assertEqual(data["code_7304_audit"]["status"], "PARTIALLY_EXECUTABLE")
        self.assertFalse(data["code_7303_audit"]["medical_records_collected"])
        self.assertFalse(data["code_7304_audit"]["medical_records_collected"])


if __name__ == "__main__":
    unittest.main()
