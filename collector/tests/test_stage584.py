import tempfile
import unittest
from pathlib import Path
from collector import stage58 as s
from test_stage58 import NOW, FakePortal
from test_stage583 import Stage583Tests

class ReviewReportTests(unittest.TestCase):
    def test_partial_and_duplicate_pages_are_review_only(self):
        with tempfile.TemporaryDirectory() as td:
            q=s.load_queue(Path(td)/"state.json")
            s.sync_portals(q,NOW,FakePortal())
            it=next(iter(q.items.values()))
            it.update(status="PENDING_OCR",total_pages=3,document_sha256="a"*64,page_evidence={"1":s._page_evidence({},Stage583Tests().page(1)),"2":s._page_evidence({},Stage583Tests().page(2))})
            report=s.build_review_report(q)
            self.assertEqual(report["candidateCount"],2)
            self.assertEqual(report["verifiedPositionCount"],0)
            self.assertTrue(all(c["verificationStatus"]=="REVIEW_REQUIRED" and c["notifyPolicy"]=="NONE" for c in report["candidates"]))
            rows={};s.merge_queue_listings(q,rows,set(),NOW)
            self.assertIsNone(rows[it["doc_key"]]["totalQuota"])
            it["document_sha256"]="bad";self.assertEqual(s.build_review_report(q)["candidateCount"],0)
    def test_invalid_candidate(self):
        with tempfile.TemporaryDirectory() as td:
            q=s.load_queue(Path(td)/"state.json");s.sync_portals(q,NOW,FakePortal())
            it=next(iter(q.items.values()));it.update(total_pages=1,document_sha256="b"*64,page_evidence={"1":{"ek1EvidenceVersion":s.EK1_VERSION,"ek1Candidates":[{"title":"Ali Veli","quota":1,"page":1,"method":"OCR_EK1_LAYOUT"}]}})
            self.assertEqual(s.build_review_report(q)["candidateCount"],0)
