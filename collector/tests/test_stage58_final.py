import gzip
import io
import json
import tempfile
import unittest
from pathlib import Path

import monitor_service as ms
from collector import stage58 as s
from collector.official_notices import BUILD, discover_results
from publish_snapshot import canonical_content_sha256
from test_stage58 import FakePortal, NOW, ROOT
from test_stage585 import evidence
from reconcile_stage5_4_1 import reconcile_snapshot_data

URL = "https://www.osym.gov.tr/"
HTML = '<a href="/TR,12345/kpss-sonuclari.html">KPSS-2026/2: Bazı Kamu Kurumlarına Yerleştirme Sonuçları Açıklandı</a>'

class FinalTests(unittest.TestCase):
    def test_only_official_explicit_result_links(self):
        good = discover_results(HTML, URL, NOW.isoformat())
        self.assertEqual(len(good), 1)
        self.assertEqual(good[0]["id"], "osym_result_2026_2")
        self.assertEqual(good[0]["notificationPolicy"], "GENERAL_RESULT_UPDATE")
        for bad in (HTML.replace("Açıklandı", "Açıklanacak"), HTML.replace("Açıklandı", "Açıklandı mı?"), HTML.replace("/TR,12345/kpss-sonuclari.html", "https://evil.test/a"), HTML.replace("/TR,12345/kpss-sonuclari.html", "/")):
            self.assertFalse(discover_results(bad, URL, NOW.isoformat()))
        self.assertFalse(discover_results(HTML, "https://evil.test/", NOW.isoformat()))

    def test_result_monitor_initial_conditional_and_preservation(self):
        class Response(io.BytesIO):
            status = 200
            headers = {"ETag": "result1"}
            def geturl(self): return URL
        calls = []
        def opener(req, **kw):
            calls.append(req.get_header("If-none-match"))
            if len(calls) > 1:
                from urllib.error import HTTPError
                raise HTTPError(URL, 304, "unchanged", {}, None)
            return Response(HTML.encode())
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p/"schedule").write_text(json.dumps({"sources":[{"id":"osym","endpoint":URL,"target_interval_minutes":0}]}))
            (p/"state").write_text(json.dumps({"sources":{"osym":{"etag":"old"}}}))
            cfg = dict(schedule_path=p/"schedule", state_path=p/"state", baseline_snapshot_gz=ROOT/"collector/data/liyakat_snapshot_v3.json.gz", output_snapshot_gz=p/"out.gz", lock_path=p/"lock", summary_path=p/"summary", opener=opener, adapter_runner=lambda *a,**k: {"announcements":[], "positions":[]}, polite_delay_s=0, force=True)
            first = ms.run_collection_cycle(**cfg)
            self.assertEqual(first["collectorBuild"]["stage"], BUILD)
            snap = json.load(gzip.open(p/"out.gz","rt"))
            self.assertEqual(len(snap["officialNotices"]),1)
            without = dict(snap); without.pop("officialNotices")
            self.assertNotEqual(canonical_content_sha256(snap),canonical_content_sha256(without))
            second = ms.run_collection_cycle(**cfg)
            self.assertEqual(second["officialNoticesCount"],1)
            self.assertEqual(calls,[None,"result1"])
            self.assertEqual(second["snapshot_version"],first["snapshot_version"])
            self.assertEqual(second["reconciliation_summary"]["orphanReferencesAfter"],0)
            self.assertEqual(len(snap["positions"]),1838)

    def test_review_metadata_separate_and_survives_reconciliation(self):
        with tempfile.TemporaryDirectory() as td:
            q=s.load_queue(Path(td)/"state.json"); s.sync_portals(q,NOW,FakePortal())
            it=next(iter(q.items.values()))
            it.update(total_pages=2,status="PENDING_OCR",document_sha256="a"*64,page_evidence={"1":evidence(1,"EK-1 Kurum Adı: Bursa\n1) Kadın olmak","Temizlik Görevlisi",1)})
            rows={};s.merge_queue_listings(q,rows,set(),NOW)
            a=rows[it["listing"]["id"]]
            self.assertIsNone(a["totalQuota"])
            self.assertEqual(a["notifyPolicy"],"NONE")
            self.assertFalse(a["stage58Review"]["documentComplete"])
            self.assertIsNone(a["stage58Review"]["candidates"][0]["quotaForReview"])
            snapshot, _=reconcile_snapshot_data({"announcements":list(rows.values()),"positions":[]},now_iso=NOW.isoformat())
            self.assertEqual(next(x for x in snapshot["announcements"] if x["id"]==a["id"])["stage58Review"],a["stage58Review"])
            self.assertFalse(any(p.get("announcementId") in rows for p in snapshot["positions"]))
            it["page_evidence"]={}
            s.merge_queue_listings(q,rows,set(),NOW)
            self.assertNotIn("stage58Review", rows[a["id"]])
