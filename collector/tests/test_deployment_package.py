import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

COLLECTOR_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = COLLECTOR_ROOT.parent
if str(COLLECTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_ROOT))

import manifest_verify as mv
import publish_snapshot as ps


def _make_ephemeral_ec_keypair(tmp: Path) -> tuple[Path, Path]:
    priv = tmp / "priv.pem"
    pub = tmp / "pub.pem"
    subprocess.run(
        ["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(priv)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["openssl", "ec", "-in", str(priv), "-pubout", "-out", str(pub)],
        check=True,
        capture_output=True,
    )
    return priv, pub


class DeploymentPackageTests(unittest.TestCase):
    def test_unsigned_manifest_is_marked_checksum_only_not_authenticity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dist = Path(td) / "dist"
            manifest = ps.build_publication_manifest(
                dist_dir=dist,
                repository="mabilgin16/liyakat-monitor",
                private_key_pem=None,
            )
            self.assertEqual("mabilgin16/liyakat-monitor", manifest["repository"])
            self.assertEqual("UNSIGNED_LOCAL_BUILD_CHECKSUM_ONLY", manifest["signatureStatus"])
            self.assertTrue(manifest["fullSnapshotUrl"].endswith("/liyakat_snapshot_v3.json.gz"))
            ok, errs = mv.verify_manifest_file(
                manifest_path=dist / "manifest.json",
                dist_dir=dist,
                require_signature=False,
                expected_repo="mabilgin16/liyakat-monitor",
            )
            self.assertTrue(ok, errs)
            ok_req, _ = mv.verify_manifest_file(
                manifest_path=dist / "manifest.json",
                dist_dir=dist,
                require_signature=True,
                expected_repo="mabilgin16/liyakat-monitor",
            )
            self.assertFalse(ok_req)

    def test_ecdsa_p256_signing_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            priv, pub = _make_ephemeral_ec_keypair(t)
            dist = t / "dist"
            manifest = ps.build_publication_manifest(
                dist_dir=dist,
                repository="mabilgin16/liyakat-monitor",
                private_key_pem=priv.read_text(encoding="utf-8"),
            )
            self.assertEqual("ECDSA_P256_SIGNED", manifest["signatureStatus"])
            ok, errs = mv.verify_manifest_file(
                manifest_path=dist / "manifest.json",
                dist_dir=dist,
                public_key_pem=pub.read_text(encoding="utf-8"),
                require_signature=True,
                expected_repo="mabilgin16/liyakat-monitor",
            )
            self.assertTrue(ok, errs)
            _, other_pub = _make_ephemeral_ec_keypair(t)
            ok_bad, _ = mv.verify_manifest_file(
                manifest_path=dist / "manifest.json",
                dist_dir=dist,
                public_key_pem=other_pub.read_text(encoding="utf-8"),
                require_signature=True,
                expected_repo="mabilgin16/liyakat-monitor",
            )
            self.assertFalse(ok_bad)

    def test_workflow_uses_least_privilege_and_approved_schedule(self) -> None:
        wf = (REPO_ROOT / ".github/workflows/liyakat-monitor.yml").read_text(encoding="utf-8")
        self.assertIn("contents: read", wf)
        self.assertIn("contents: write", wf)
        self.assertIn("\n  schedule:\n", wf)
        self.assertIn("cron: '*/30 * * * *'", wf)
        self.assertIn("vars.LIYAKAT_AUTO_PUBLISH_ENABLED == 'true'", wf)
        self.assertIn("--require-signature", wf)
        self.assertIn("--require-signing-key", wf)
        self.assertIn("LIYAKAT_AUTO_PUBLISH_ENABLED", wf)
        self.assertIn("--mode collect", wf)
        self.assertNotIn("monitor_dry_run_ok", wf)

    def test_standalone_excludes_android_source_raw_pdfs_and_private_keys(self) -> None:
        self.assertFalse((REPO_ROOT / "app").exists())
        self.assertFalse((REPO_ROOT / "build.gradle.kts").exists())
        self.assertFalse((REPO_ROOT / "debug.keystore").exists())
        self.assertEqual([], list(REPO_ROOT.rglob("*.pdf")))
        self.assertEqual([], list(REPO_ROOT.rglob("*.pem")))
        self.assertEqual([], list(REPO_ROOT.rglob("*.key")))


if __name__ == "__main__":
    unittest.main()
