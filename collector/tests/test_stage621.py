"""Owner capture regression tests using reconstructed SBB listing fixtures."""
import copy
import gzip
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from collector.sbb_owner_capture import capture_from_result, validate_envelope, write_capture, digest
from collector.sbb_adapter import ROOT, SOURCE, is_sbb_listing, parse_sbb_listing
from test_stage62 import NOW, BASE, html, Response
import monitor_service as ms
from publish_snapshot import canonical_content_sha256

UTC = NOW.astimezone(timezone.utc)
ORIGIN = "OWNER_CAPTURE_REVIEW_REQUIRED"

def capture(now=UTC, markup=None):
    return capture_from_result({"http_status":200, **parse_sbb_listing(markup or html(), now)}, now)

class OwnerCaptureTests(unittest.TestCase):
    def test_roundtrip_only_public_fields(self):
        ev = capture()
        rows,cov = validate_envelope(ev,UTC)
        self.assertEqual(cov["expectedListings"],5)
        self.assertEqual(len(rows),4)
        self.assertEqual({a["id"] for a in rows},{a["id"] for a in parse_sbb_listing(html(),UTC)["announcements"]})
        self.assertNotIn("kod=",json.dumps(ev))
        for a in rows:
            self.assertEqual(a["sbbEvidenceOrigin"],ORIGIN)
            self.assertEqual(a["verificationStatus"],"REVIEW_REQUIRED")
            self.assertEqual(a["notifyPolicy"],"NONE")
            self.assertIsNone(a["totalQuota"])
            self.assertIsNone(a["lastVerifiedIso"])

    def test_partial_capture_rejected(self):
        with self.assertRaises(ValueError):
            capture(markup=html(count=188))
        with self.assertRaises(ValueError):
            capture_from_result({"http_status":403, **parse_sbb_listing(html(),UTC)},UTC)

    def test_hash_schema_replay_age_conflicts(self):
        ev=capture()
        for mutate,rehash in [
            (lambda e:e["payload"]["listings"][0].update(title="changed"),False),
            (lambda e:e["payload"]["listings"][0].update(quota=50),True),
            (lambda e:e["payload"]["listings"][0].update(title="https://example.com"),True),
            (lambda e:e["payload"].update(expectedListings=999),True),
            (lambda e:e["payload"]["listings"].append(e["payload"]["listings"][0]),True),
        ]:
            bad=copy.deepcopy(ev); mutate(bad)
            if rehash: bad["payloadSha256"]=digest(bad["payload"])
            with self.assertRaises(ValueError): validate_envelope(bad,UTC)
        for now in (UTC-timedelta(seconds=1),UTC+timedelta(hours=2,seconds=1)):
            with self.assertRaises(ValueError): validate_envelope(ev,now)
        for old in ({"capturedAtUtc":(UTC+timedelta(seconds=1)).isoformat(),"payloadSha256":ev["payloadSha256"]},
                    {"capturedAtUtc":UTC.isoformat(),"payloadSha256":"0"*64}):
            with self.assertRaises(ValueError): validate_envelope(ev,UTC+timedelta(minutes=1),previous=old)
        with self.assertRaises(ValueError):
            validate_envelope(ev,UTC+timedelta(minutes=2),direct_success=(UTC+timedelta(minutes=1)).isoformat())

    def test_real_cycle_owner_fallback_repeat_stale_direct_priority(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)
            (p/"schedule").write_text(json.dumps({"sources":[{"id":SOURCE,"endpoint":ROOT,"target_interval_minutes":0}]}))
            write_capture(p/"evidence",capture())
            value=403
            def open_fn(req,**kw):
                if isinstance(value,int): raise HTTPError(ROOT,value,"test",{},None)
                return Response(value.encode())
            cfg=dict(schedule_path=p/"schedule",state_path=p/"state",baseline_snapshot_gz=BASE,
                output_snapshot_gz=p/"out.gz",lock_path=p/"lock",summary_path=p/"summary",
                opener=open_fn,polite_delay_s=0,force=True)
            def cycle(now):
                with patch.dict("os.environ",{"LIYAKAT_SBB_OWNER_EVIDENCE_PATH":str(p/"evidence")}),patch.object(ms,"now_istanbul_iso",return_value=now.isoformat()),patch.object(ms,"datetime",wraps=datetime) as dt:
                    dt.now.return_value=now
                    result=ms.run_collection_cycle(**cfg)
                state=json.loads((p/"state").read_text())["sources"][SOURCE]
                snap=json.load(gzip.open(p/"out.gz","rt"))
                return result,state,snap
            result,state,snap=cycle(UTC)
            self.assertEqual(state["accessibility_status"],"ACCESS_RESTRICTED")
            self.assertTrue(state["stale"])
            self.assertTrue(state["sbbCoverage"]["ownerCapture"]["snapshotAccepted"])
            self.assertEqual(len([a for a in snap["announcements"] if a.get("sbbEvidenceOrigin")==ORIGIN]),4)
            self.assertEqual(len(snap["positions"]),1838)
            first=canonical_content_sha256(snap)
            result,state,snap=cycle(UTC+timedelta(minutes=10))
            self.assertEqual(canonical_content_sha256(snap),first)
            result,state,snap=cycle(UTC+timedelta(hours=3))
            self.assertEqual(state["sbbCoverage"]["ownerCapture"]["status"],"OWNER_CAPTURE_REJECTED")
            self.assertEqual(canonical_content_sha256(snap),first)
            value=html()
            result,state,snap=cycle(UTC+timedelta(hours=3,minutes=1))
            self.assertEqual(state["accessibility_status"],"VERIFIED_PUBLIC_SOURCE")
            self.assertFalse(any(a.get("sbbEvidenceOrigin")==ORIGIN for a in snap["announcements"]))
            self.assertTrue(state["sbbCoverage"]["complete"])

    def test_workflow_data_only_and_release_guards(self):
        wf=(Path(__file__).resolve().parents[2]/".github/workflows/liyakat-monitor.yml").read_text()
        self.assertIn("FETCH_HEAD:sbb-listing.json",wf)
        self.assertIn("2097152",wf)
        self.assertIn("git fetch --no-tags --depth=1 origin refs/heads/sbb-public-evidence",wf)
        self.assertIn("env.PUBLICATION_MODE == 'production'",wf)
        self.assertIn("--require-signing-key",wf)
