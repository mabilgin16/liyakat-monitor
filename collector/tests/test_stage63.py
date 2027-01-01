"""Cold-cache retention, no stale-feed promotion and production isolation."""
import gzip, json, os, tempfile, unittest
from pathlib import Path
from datetime import timedelta, datetime
from unittest.mock import patch
from urllib.error import HTTPError
import monitor_service as ms
from collector.sbb_owner_capture import write_capture, read_accepted_archive
from test_stage621 import capture, UTC, ORIGIN
from test_stage62 import BASE, ROOT, SOURCE
from collector.live_adapters import SOURCE_ADAPTER_CONFIGS
from collector.stage58 import process_queue
import inspect

class FinalTests(unittest.TestCase):
    def test_cold_validation_cache_recovers_only_accepted_archive(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)
            (p/'schedule').write_text(json.dumps({'sources':[{'id':SOURCE,'endpoint':ROOT,'target_interval_minutes':0}]}))
            write_capture(p/'evidence',capture())
            archive=p/'stage63_sbb_validation_archive.json'
            def opener(*a,**k): raise HTTPError(ROOT,403,'test',{},None)
            cfg=dict(schedule_path=p/'schedule',state_path=p/'state',baseline_snapshot_gz=BASE,
                     output_snapshot_gz=p/'out.gz',lock_path=p/'lock',summary_path=p/'summary',
                     opener=opener,polite_delay_s=0,force=True)
            def reset(scope):
                (p/'out.gz').unlink(missing_ok=True)
                (p/'state').write_text(json.dumps({'stage61Scope':scope,'sources':{}}))
            def cycle(now):
                with patch.dict(os.environ,{'LIYAKAT_SBB_OWNER_EVIDENCE_PATH':str(p/'evidence')}),patch.object(ms,'now_istanbul_iso',return_value=now.isoformat()),patch.object(ms,'datetime',wraps=datetime) as dt:
                    dt.now.return_value=now
                    ms.run_collection_cycle(**cfg)
                state=json.loads((p/'state').read_text())['sources'][SOURCE]
                snap=json.load(gzip.open(p/'out.gz','rt'))
                return state,[a for a in snap['announcements'] if a.get('sbbEvidenceOrigin')==ORIGIN],snap
            reset('validation')
            state,rows,_=cycle(UTC+timedelta(hours=3))
            self.assertEqual(rows,[])
            self.assertFalse(archive.exists())
            reset('validation')
            state,rows,_=cycle(UTC)
            self.assertEqual(len(rows),4)
            self.assertTrue(archive.exists())
            reset('validation')
            state,rows,snap=cycle(UTC+timedelta(hours=3))
            self.assertEqual(len(rows),4)
            self.assertTrue(state['stale'])
            self.assertFalse(state['sbbCoverage']['ownerCapture']['fresh'])
            self.assertEqual(state['sbbCoverage']['acceptedArchive']['restoredListingGroups'],4)
            self.assertEqual(len(snap['positions']),1838)
            self.assertTrue(all(a['verificationStatus']=='REVIEW_REQUIRED' and a['notifyPolicy']=='NONE' and a['totalQuota'] is None for a in rows))
            reset('production')
            state,rows,_=cycle(UTC+timedelta(hours=3))
            self.assertEqual(rows,[])
            self.assertNotIn('acceptedArchive',state['sbbCoverage'])
            reset('validation')
            archive.write_text('{}')
            state,rows,_=cycle(UTC+timedelta(hours=3))
            self.assertEqual(rows,[])

    def test_archive_age_and_replay(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'archive'
            ev=capture()
            write_capture(p,ev)
            rows,meta=read_accepted_archive(p,UTC+timedelta(days=3))
            self.assertFalse(meta['fresh'])
            self.assertFalse(meta['complete'])
            self.assertEqual(len(rows),4)
            for now in (UTC-timedelta(seconds=1),UTC+timedelta(days=31)):
                with self.assertRaises(ValueError): read_accepted_archive(p,now)
            with self.assertRaises(ValueError): read_accepted_archive(p,UTC+timedelta(days=3),previous={'capturedAtUtc':(UTC+timedelta(seconds=1)).isoformat(),'payloadSha256':ev['payloadSha256']})
            with self.assertRaises(ValueError): read_accepted_archive(p,UTC+timedelta(days=3),direct_success=(UTC+timedelta(seconds=1)).isoformat())

    def test_route_budget_and_workflow(self):
        root=Path(__file__).resolve().parents[2]
        sc={a['id']:a['endpoint'] for a in json.loads((root/'collector/monitoring_schedule.json').read_text())['sources']}
        self.assertEqual(sc['egm'],'https://www.egm.gov.tr/duyurular')
        self.assertEqual(sc['egm'],SOURCE_ADAPTER_CONFIGS['egm']['listing_url'])
        sig=inspect.signature(process_queue)
        self.assertEqual(sig.parameters['max_steps'].default,40)
        self.assertEqual(sig.parameters['budget_seconds'].default,420)
        wf=(root/'.github/workflows/liyakat-monitor.yml').read_text()
        self.assertEqual(wf.count('collector/data/stage63_sbb_validation_archive.json'),2)
        self.assertIn('liyakat-v61-${{ env.PUBLICATION_MODE }}-${{ github.ref }}-',wf)
        self.assertIn('--require-signing-key',wf)
