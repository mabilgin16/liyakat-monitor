"""Aşama 5.4.1 harici artifact ZIP regresyon doğrulayıcısı birim testleri."""
from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from manifest_verify import sign_manifest_ecdsa_p256
from verify_artifact_stage5_4_1 import (
    EXPECTED_HISTORICAL_RECORDS,
    EXPECTED_HISTORICAL_SHA256,
    verify_artifact,
)


def _gzip_bytes(obj: dict) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    import io
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        gz.write(raw)
    return buf.getvalue()


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class VerifyArtifactStage541Tests(unittest.TestCase):
    def _build_synthetic_v5_zip(
        self,
        dest_zip: Path,
        include_hist: bool = True,
        priv_key_pem: str | None = None,
        tamper_manifest_sha: bool = False,
        add_zip_slip: bool = False,
    ) -> None:
        v5_snap = {
            "schemaVersion": 1,
            "snapshotVersion": 5,
            "generatedAtIso": "2026-12-23T08:00:00+03:00",
            "announcements": [
                {
                    "id": "old_saglik_939",
                    "sourceId": "saglik",
                    "officialInstitution": "Sağlık Bakanlığı",
                    "title": "8.939 Sürekli İşçi Alım İlanı",
                    "totalQuota": 939,
                    "lifecycleState": "ACTIVE",
                },
                {
                    "id": "old_egm_police",
                    "sourceId": "egm",
                    "officialInstitution": "Emniyet Genel Müdürlüğü",
                    "title": "EGM 16 Sürekli İşçi Alımı",
                    "category": "POLISLIK",
                    "employmentType": "POLICE_RECRUITMENT",
                    "lifecycleState": "ACTIVE",
                },
                {
                    "id": "old_cte_condolence",
                    "sourceId": "cte",
                    "officialInstitution": "Ceza ve Tevkifevleri Genel Müdürlüğü",
                    "title": "Vefat Eden Personelimiz İçin Başsağlığı Mesajı",
                    "lifecycleState": "ACTIVE",
                },
                {
                    "id": "old_cte_334_open",
                    "sourceId": "cte",
                    "officialInstitution": "Ceza ve Tevkifevleri Genel Müdürlüğü",
                    "title": "334 Sözleşmeli Personel Alımı",
                    "lifecycleState": "ACTIVE",
                },
                {
                    "id": "old_adalet_18",
                    "sourceId": "adalet",
                    "officialInstitution": "Adalet Bakanlığı",
                    "title": "2026 Yılı Sözleşmeli Mühendis Alımı İlanı",
                    "lifecycleState": "DATE_UNKNOWN",
                },
                {
                    "id": "old_adalet_22",
                    "sourceId": "adalet",
                    "officialInstitution": "Adalet Bakanlığı",
                    "title": "Sözleşmeli Bilişim Personeli Alımı İlanı",
                    "lifecycleState": "DATE_UNKNOWN",
                },
            ],
            "positions": [
                {
                    "id": "old_saglik_pos_939",
                    "announcementId": "old_saglik_939",
                    "title": "Sürekli İşçi",
                    "quota": 939,
                },
                {
                    "id": "old_adalet_22_pos",
                    "announcementId": "old_adalet_22",
                    "institution": "Adalet Bakanlığı",
                    "title": "Sözleşmeli Bilişim Personeli",
                    "quota": 22,
                    "kpssFreeOfficiallyVerified": True,
                },
            ],
        }
        snap_bytes = _gzip_bytes(v5_snap)
        snap_sha = ("0" * 64) if tamper_manifest_sha else _sha256_bytes(snap_bytes)

        manifest = {
            "schemaVersion": 1,
            "repository": "mabilgin16/liyakat-monitor",
            "snapshotVersion": 5,
            "snapshotSizeBytes": len(snap_bytes),
            "snapshotSha256": snap_sha,
            "fullSnapshotUrl": "https://github.com/mabilgin16/liyakat-monitor/releases/latest/download/liyakat_snapshot_v5.json.gz",
            "privacyGuarantee": "PUBLIC_RECRUITMENT_DATA_ONLY_NO_PII",
        }
        hist_path = ROOT / "data" / "liyakat_historical_v5.json.gzbin"
        hist_bytes = hist_path.read_bytes() if (include_hist and hist_path.exists()) else None
        if hist_bytes is not None:
            manifest["historicalAssetUrl"] = "https://github.com/mabilgin16/liyakat-monitor/releases/latest/download/liyakat_historical_v5.json.gzbin"
            manifest["historicalSizeBytes"] = len(hist_bytes)
            manifest["historicalSha256"] = _sha256_bytes(hist_bytes)

        if priv_key_pem:
            manifest = sign_manifest_ecdsa_p256(manifest, priv_key_pem)

        with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("dist/manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            zf.writestr("dist/liyakat_snapshot_v5.json.gz", snap_bytes)
            if hist_bytes is not None:
                zf.writestr("dist/liyakat_historical_v5.json.gzbin", hist_bytes)
            if add_zip_slip:
                zf.writestr("../evil.txt", "blocked")

    def test_synthetic_v5_reconciles_all_defects_and_never_modifies_input(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            priv = d / "priv.pem"
            pub = d / "pub.pem"
            subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(priv)], check=True, capture_output=True)
            subprocess.run(["openssl", "ec", "-in", str(priv), "-pubout", "-out", str(pub)], check=True, capture_output=True)

            artifact = d / "synthetic_run2_v5.zip"
            report_path = d / "report.json"
            reconciled_out = d / "reconciled.json.gz"
            self._build_synthetic_v5_zip(artifact, include_hist=True, priv_key_pem=priv.read_text(encoding="utf-8"))
            sha_before = hashlib.sha256(artifact.read_bytes()).hexdigest()

            rc, report = verify_artifact(
                artifact_path=artifact,
                report_path=report_path,
                reconciled_output_path=reconciled_out,
                public_key_pem=pub.read_text(encoding="utf-8"),
                require_signature=True,
                now_iso="2026-12-24T12:00:00+03:00",
            )
            sha_after = hashlib.sha256(artifact.read_bytes()).hexdigest()

            self.assertEqual(rc, 0, json.dumps(report.get("checks"), ensure_ascii=False))
            self.assertTrue(report["overallPassed"])
            self.assertEqual(sha_before, sha_after)
            self.assertTrue(report["artifact"]["originalArtifactUnmodified"])
            self.assertTrue(report_path.exists())
            self.assertTrue(reconciled_out.exists())
            self.assertEqual(report["manifestVerification"]["authenticityMode"], "ECDSA_P256_VERIFIED")
            self.assertEqual(report["historicalArchive"]["source"], "INSIDE_ARTIFACT_ZIP")
            self.assertEqual(report["historicalArchive"]["recordCount"], EXPECTED_HISTORICAL_RECORDS)
            self.assertEqual(report["historicalArchive"]["actualSha256"], EXPECTED_HISTORICAL_SHA256)

            # Before reconciliation must have caught all synthetic defects
            defect_kinds = {item["kind"] for item in report["defectsFoundBeforeReconciliation"]}
            self.assertIn("UNRELATED_OR_EXCLUDED_RECORD", defect_kinds)
            self.assertIn("CIVILIAN_MISCLASSIFIED_AS_POLICE_OR_MILITARY", defect_kinds)
            self.assertIn("TRUNCATED_TURKISH_QUOTA_SAGLIK", defect_kinds)
            self.assertIn("CLOSED_EGM_16_SHOWN_OPEN", defect_kinds)
            self.assertIn("CLOSED_CTE_334_SHOWN_OPEN", defect_kinds)
            self.assertIn("ADALET_22_FALSELY_KPSS_FREE", defect_kinds)
            # After reconciliation: zero remaining invalid records
            self.assertEqual(report["remainingInvalidRecordsAfterReconciliation"], [])
            self.assertEqual(report["reconciliationDelta"]["removedInvalidCount"], 1)

    def test_tampered_snapshot_hash_fails_verification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            artifact = d / "tampered.zip"
            self._build_synthetic_v5_zip(artifact, tamper_manifest_sha=True)
            rc, report = verify_artifact(artifact_path=artifact, now_iso="2026-12-24T12:00:00+03:00")
            self.assertEqual(rc, 1)
            self.assertFalse(report["overallPassed"])
            self.assertFalse(report["manifestVerification"]["passed"])

    def test_zip_slip_member_is_rejected_and_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            artifact = d / "zipslip.zip"
            self._build_synthetic_v5_zip(artifact, add_zip_slip=True)
            rc, report = verify_artifact(artifact_path=artifact, now_iso="2026-12-24T12:00:00+03:00")
            self.assertEqual(rc, 1)
            self.assertGreater(len(report["archiveSafety"]["rejectedMembers"]), 0)
            self.assertFalse((d / "evil.txt").exists())

    def test_corrupt_or_missing_artifact_returns_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            rc_missing, _ = verify_artifact(artifact_path=d / "missing.zip")
            self.assertEqual(rc_missing, 2)
            bad = d / "not_a_zip.zip"
            bad.write_bytes(b"corrupt")
            rc_bad, _ = verify_artifact(artifact_path=bad)
            self.assertEqual(rc_bad, 2)


if __name__ == "__main__":
    unittest.main()
