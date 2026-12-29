"""Offline regressions: real ECDSA ephemeral key, fake GitHub transport, no deployment."""
import gzip
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import release_guard as g
import publish_snapshot as ps
from manifest_verify import verify_manifest_file

ROOT = Path(__file__).resolve().parents[2]


class Stage61(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keydir = tempfile.TemporaryDirectory()
        p = Path(cls.keydir.name)
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout",
                        "-out", str(p / "private.pem")], check=True, capture_output=True)
        subprocess.run(["openssl", "ec", "-in", str(p / "private.pem"), "-pubout",
                        "-out", str(p / "public.pem")], check=True, capture_output=True)
        cls.private = (p / "private.pem").read_text()
        cls.public = (p / "public.pem").read_text()

    @classmethod
    def tearDownClass(cls):
        cls.keydir.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.remote = self.root / "release"
        self.env = patch.dict(os.environ, {"GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": g.REPO,
                                          "GITHUB_SHA": "a" * 40})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.high = 20
        self.calls = []
        self.make_remote(20)
        self.transport = patch.object(g, "command", side_effect=self.fake_command)
        self.transport.start()
        self.addCleanup(self.transport.stop)

    def make_remote(self, v):
        if self.remote.exists():
            shutil.rmtree(self.remote)
        self.remote.mkdir()
        s = self.root / "seed.gz"
        data = {"schemaVersion": 1, "snapshotVersion": v, "generatedAtIso": "2026-12-29T15:07:38+03:00",
                "announcements": [{"id": "a"}], "positions": [], "qualificationCodes": [],
                "graduationPrograms": []}
        self.write_gzip(s, data)
        state = self.root / "seed_state.json"
        g.write_json(state, {"sources": {"iskur": {}}, "last_good_snapshot_version": v,
                             "last_content_sha256": ps.canonical_content_sha256(data)})
        ps.build_publication_manifest(s, dist_dir=self.remote, snapshot_version=v, state_path=state,
                                      private_key_pem=self.private)
        self.remote_version = v
        self.high = max(self.high, v)

    @staticmethod
    def write_gzip(path, data):
        with gzip.open(path, "wt", encoding="utf-8") as f:
            json.dump(data, f)

    def fake_command(self, *args):
        self.calls.append(args)
        if args[:2] == ("git", "ls-remote"):
            return "".join(f"{'a'*40}\trefs/tags/snapshot-v{n}\n" for n in range(20, self.high + 1))
        if args[:3] == ("gh", "release", "view"):
            return json.dumps({"tagName": f"snapshot-v{self.remote_version}", "isDraft": False, "isPrerelease": False})
        if args[:3] == ("gh", "release", "download"):
            target = Path(args[args.index("--dir") + 1])
            for i, a in enumerate(args):
                if a == "--pattern":
                    shutil.copyfile(self.remote / args[i + 1], target / args[i + 1])
            return ""
        if args[:3] == ("gh", "api", "--method"):
            return "{}"
        if args[:3] == ("gh", "release", "create"):
            return "test-only"
        self.fail(f"Unexpected command {args}")

    def prepare(self, scope="production"):
        return g.prepare(self.data, scope, self.public)

    def collect(self, change=True):
        p = self.data / "latest_good_snapshot.json.gz"
        data = g.snapshot(p)
        state = g.read_json(self.data / "monitor_state.json")
        if change:
            data["announcements"].append({"id": "b"})
            data["snapshotVersion"] += 1
            self.write_gzip(p, data)
        sha = ps.canonical_content_sha256(data)
        state.update(last_good_snapshot_version=data["snapshotVersion"], last_content_sha256=sha)
        g.write_json(self.data / "monitor_state.json", state)
        g.write_json(self.data / "last_run_summary.json", {"status": "COLLECTED_UPDATED" if change else "COLLECTED_UNCHANGED",
                     "content_sha256": sha, "snapshot_version": data["snapshotVersion"]})

    def build(self, scope="production"):
        return g.build(self.data, scope, self.public, self.private if scope == "production" else None)

    def writes(self):
        return [a for a in self.calls if a[:2] == ("gh", "api") or a[:3] == ("gh", "release", "create")]

    def test_v20_to_v23_signed_preserves_data_and_history(self):
        self.prepare()
        self.collect()
        result = self.build()
        self.assertEqual(23, result["nextVersion"])
        m = g.check_bundle(self.data / "dist", self.public, min_version=23)
        self.assertEqual(2, m["counts"]["announcements"])
        self.assertEqual(g.HIST_SHA, m["historicalSha256"])
        self.assertIn("/snapshot-v23/", m["fullSnapshotUrl"])
        self.assertEqual(23, g.read_json(self.data / "monitor_state.json")["last_good_snapshot_version"])
        self.assertEqual(23, g.snapshot(self.data / "latest_good_snapshot.json.gz")["snapshotVersion"])
        self.assertEqual([], self.writes())

    def test_floor_applies_even_if_no_change(self):
        self.prepare(); self.collect(False)
        self.assertEqual(23, self.build()["nextVersion"])
        self.assertFalse(g.read_json(self.data / "dist" / "manifest.json")["dataChanged"])

    def test_validation_cache_continues_only_on_same_verified_baseline(self):
        self.prepare("validation"); self.collect(); self.build("validation")
        shutil.rmtree(self.data / "stage61_previous")
        shutil.rmtree(self.data / "dist")
        self.prepare("validation")
        self.assertEqual(23, g.snapshot(self.data / "latest_good_snapshot.json.gz")["snapshotVersion"])
        self.collect()
        self.assertEqual(24, self.build("validation")["nextVersion"])
        shutil.rmtree(self.data / "stage61_previous")
        shutil.rmtree(self.data / "dist")
        self.make_remote(23)
        self.prepare("validation")
        self.assertEqual(23, g.snapshot(self.data / "latest_good_snapshot.json.gz")["snapshotVersion"])
        self.assertEqual(1, len(g.snapshot(self.data / "latest_good_snapshot.json.gz")["announcements"]))

    def test_highest_tag_even_if_latest_older(self):
        self.high = 26
        self.prepare(); self.collect()
        self.assertEqual(27, self.build()["nextVersion"])

    def test_same_content_v23_exact_immutable_no_remote_writes(self):
        self.make_remote(23)
        self.prepare(); self.collect(False)
        p = self.build()
        self.assertFalse(p["createRelease"])
        for name in ("manifest.json", "manifest.json.sha256", g.snap_name(23), g.HIST):
            self.assertEqual((self.remote / name).read_bytes(), (self.data / "dist" / name).read_bytes())
        self.assertEqual("UNCHANGED_NO_RELEASE_WRITE", g.publish(self.data / "dist", self.public))
        self.assertEqual([], self.writes())

    def test_new_content_v23_to_v24_and_reserve_new_tag(self):
        self.make_remote(23)
        self.prepare(); self.collect()
        self.assertEqual(24, self.build()["nextVersion"])
        self.assertEqual("CREATED_snapshot-v24", g.publish(self.data / "dist", self.public))
        reserve, create = self.writes()
        self.assertIn("ref=refs/tags/snapshot-v24", reserve)
        self.assertIn("--verify-tag", create)
        self.assertNotIn("--clobber", create)

    def test_remote_conflict_after_build_no_write(self):
        self.prepare(); self.collect(); self.build()
        self.high = 23
        with self.assertRaisesRegex(ValueError, "changed"):
            g.publish(self.data / "dist", self.public)
        self.assertEqual([], self.writes())

    def test_atomic_reservation_failure_never_calls_create(self):
        self.prepare(); self.collect(); self.build()
        def fail_reservation(*args):
            if args[:2] == ("gh", "api"):
                raise RuntimeError("existing tag")
            return self.fake_command(*args)
        with patch.object(g, "command", side_effect=fail_reservation):
            with self.assertRaisesRegex(RuntimeError, "existing tag"):
                g.publish(self.data / "dist", self.public)
        self.assertEqual([], self.writes())

    def test_production_ignores_test_cache_even_ahead(self):
        state = {"sources": {"bad": {}}, "last_good_snapshot_version": 99,
                 "last_content_sha256": "bad", "stage61Scope": "validation"}
        g.write_json(self.data / "monitor_state.json", state)
        self.write_gzip(self.data / "latest_good_snapshot.json.gz", {"snapshotVersion": 99})
        self.prepare()
        self.assertEqual(20, g.snapshot(self.data / "latest_good_snapshot.json.gz")["snapshotVersion"])
        self.assertNotIn("bad", g.read_json(self.data / "monitor_state.json")["sources"])

    def test_production_cache_exact_snapshot_retains_operational_state(self):
        shutil.copyfile(self.remote / g.snap_name(20), self.data / "latest_good_snapshot.json.gz")
        state = g.read_json(self.remote / "monitor_state.json")
        state.update(stage61Scope="production", marker="preserved")
        g.write_json(self.data / "monitor_state.json", state)
        self.prepare()
        self.assertEqual("preserved", g.read_json(self.data / "monitor_state.json")["marker"])

    def test_same_version_wrong_hash_cache_reset(self):
        state = g.read_json(self.remote / "monitor_state.json")
        state.update(stage61Scope="production", marker="bad")
        g.write_json(self.data / "monitor_state.json", state)
        self.write_gzip(self.data / "latest_good_snapshot.json.gz", {"snapshotVersion": 20})
        self.prepare()
        self.assertNotIn("marker", g.read_json(self.data / "monitor_state.json"))
        self.assertEqual(g.sha256_file(self.remote / g.snap_name(20)),
                         g.sha256_file(self.data / "latest_good_snapshot.json.gz"))

    def test_validation_unsigned_even_if_signed_baseline_and_cannot_publish(self):
        self.prepare("validation"); self.collect()
        result = self.build("validation")
        self.assertFalse(result["createRelease"])
        m = g.check_bundle(self.data / "dist", None, signed=False, min_version=23)
        self.assertNotIn("signature", m)
        ok, _ = verify_manifest_file(self.data / "dist" / "manifest.json", self.data / "dist",
                                    public_key_pem=self.public, require_signature=True)
        self.assertFalse(ok)
        with self.assertRaisesRegex(ValueError, "scope"):
            g.publish(self.data / "dist", self.public)

    def test_reject_signing_key_in_validation_and_non_main_production(self):
        self.prepare("validation"); self.collect()
        with self.assertRaisesRegex(ValueError, "must not"):
            g.build(self.data, "validation", self.public, self.private)
        with patch.dict(os.environ, {"GITHUB_REF": "refs/heads/stage572-integration"}):
            with self.assertRaisesRegex(ValueError, "main"):
                g.approved_scope("production")

    def test_missing_key_and_quarantine_stop_before_dist(self):
        with self.assertRaisesRegex(ValueError, "key missing"):
            g.prepare(self.data, "production", None)
        self.prepare()
        g.write_json(self.data / "last_run_summary.json", {"status":"QUARANTINED_PREVIOUS_PRESERVED"})
        with self.assertRaisesRegex(ValueError, "quarantine"):
            self.build()
        self.assertFalse((self.data / "dist").exists())

    def test_tampered_signed_baseline_fails(self):
        p = self.remote / g.snap_name(20)
        p.write_bytes(p.read_bytes() + b"tampered")
        with self.assertRaisesRegex(ValueError, "Invalid artifact"):
            self.prepare()

    def test_local_builder_same_version_conflict_and_byte_stability(self):
        d = self.root / "local"
        s = self.root / "local.gz"
        data = g.snapshot(self.remote / g.snap_name(20))
        self.write_gzip(s, data)
        m = ps.build_publication_manifest(s, dist_dir=d, snapshot_version=20)
        old = (d / "manifest.json").read_bytes()
        self.assertEqual(m, ps.build_publication_manifest(s, dist_dir=d, snapshot_version=20))
        self.assertEqual(old, (d / "manifest.json").read_bytes())
        data["announcements"].append({"id": "z"})
        self.write_gzip(s, data)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            ps.build_publication_manifest(s, dist_dir=d, snapshot_version=20)
        self.assertEqual(old, (d / "manifest.json").read_bytes())

    def test_workflow_has_separate_cache_and_no_asset_overwrite(self):
        wf = (ROOT / ".github/workflows/liyakat-monitor.yml").read_text()
        self.assertNotIn("liyakat-monitor-state-", wf)
        self.assertEqual(3, wf.count("liyakat-v61-${{ env.PUBLICATION_MODE }}-${{ github.ref }}-"))
        self.assertNotIn("--clobber", wf)
        self.assertIn("if: env.PUBLICATION_MODE == 'production'", wf)
        self.assertIn("if: env.PUBLICATION_MODE == 'validation'", wf)
        self.assertIn("github.ref == 'refs/heads/main'", wf)

if __name__ == "__main__":
    unittest.main()
