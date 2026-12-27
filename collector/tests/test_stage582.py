"""Stage 5.8.2 regression tests; network responses are controlled fixtures."""
import hashlib
import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs
from collector import stage58 as s
from collector.dedup_and_validation import enforce_referential_integrity, _count_orphan_references
from collector.iskur_nationwide_adapter import collect_iskur_portal
from test_stage58 import NOW, FakePortal, Resp
from test_stage581 import group, row


class Stage582Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"state.json"
        self.q = s.load_queue(self.path)
        self.portal = FakePortal()
        s.sync_portals(self.q, NOW, self.portal)

    def page(self, num, text="Meslek Adı: Büro Personeli\nKontenjan: 3", ok=True, method="NATIVE_TEXT"):
        return dict(page_number=num, ok=ok, text=text, method=method, mean_confidence=95, lines=[])

    def result(self, data, kw, pages, total):
        return dict(ok=True, sha256=hashlib.sha256(data).hexdigest(), source_url=kw["source_url"],
                    total_pages=total, pages=pages, document_type="NATIVE_TEXT_PDF")

    def test_deadline_before_unattempted_and_exact_time(self):
        items = list(self.q.items.values())
        for it, delta in zip(items, (3, 1, 2)):
            it["deadline_iso"] = (NOW+timedelta(hours=delta)).isoformat()
        items[1]["last_attempt_iso"] = NOW.isoformat()
        seen = []
        def proc(data, **kw):
            seen.append(kw["source_url"])
            return self.result(data, kw, [self.page(1)], 1)
        s.process_queue(self.q, NOW, self.portal, max_steps=1, processor=proc, environment={})
        self.assertEqual(seen, [items[1]["document_url"]])

    def test_contiguous_batch_resume_and_review_candidate(self):
        def first(data, **kw):
            self.assertEqual(kw["max_pages_override"], 3)
            return self.result(data, kw, [self.page(1), self.page(2, ok=False), self.page(3)], 3)
        r = s.process_queue(self.q, NOW, self.portal, processor=first, environment={})
        self.assertEqual(r["pagesProcessedThisRun"], 3)
        q = s.load_queue(self.path)
        self.assertTrue(all(i["next_page"]==2 and list(i["page_evidence"])==["1"] for i in q.items.values()))
        def other(data, **kw):
            self.assertEqual(kw["start_page"], 2)
            return self.result(data, kw, [self.page(2, "Şartlar."), self.page(3, "test@example.com")], 3)
        r = s.process_queue(q, NOW+timedelta(minutes=30), self.portal, processor=other, environment={})
        self.assertEqual(r["completed_documents"], 3)
        self.assertEqual(r["pagesProcessedThisRun"], 6)
        anns = {}
        s.merge_queue_listings(q, anns, set(), NOW)
        for a in anns.values():
            self.assertEqual(a["stage582PositionCandidates"][0]["quota"], 3)
            self.assertEqual(a["stage582PositionCandidates"][0]["verificationStatus"], "REVIEW_REQUIRED")
            self.assertIsNone(a["totalQuota"])
            self.assertEqual(a["notifyPolicy"], "NONE")
        self.assertNotIn("test@example.com", q.state_path and Path(q.state_path).read_text())

    def test_stage581_queue_revision_migrates_without_restarting(self):
        from collector.turkish_ocr_pipeline import PIPELINE_VERSION, PREPROCESS_VERSION, PARSER_VERSION
        for it in self.q.items.values():
            it.update(processing_revision="|".join(("stage58-v1", PIPELINE_VERSION, PREPROCESS_VERSION, PARSER_VERSION, "old-engine", "True")),
                      document_sha256=hashlib.sha256(self.portal.doc).hexdigest(), next_page=2,
                      total_pages=2, page_evidence={"1":{"method":"NATIVE_TEXT"}}, status="PENDING_OCR")
        self.q.save()
        q = s.load_queue(self.path)
        def proc(data, **kw):
            self.assertEqual(kw["start_page"], 2)
            return self.result(data, kw, [self.page(2)], 2)
        r = s.process_queue(q, NOW, self.portal, processor=proc, environment={"tur_available":False})
        self.assertEqual(r["completed_documents"], 3)
        self.assertTrue(all(i["page_evidence"]["1"]=={"method":"NATIVE_TEXT"} for i in q.items.values()))

    def test_ambiguous_or_weak_candidate_rejected(self):
        self.assertFalse(s._role_candidates(self.page(1, "Meslek Adı: Ali Veli\nKontenjan: 3")))
        self.assertFalse(s._role_candidates(self.page(1, "Meslek: Büro Personeli\nKontenjan: 3\nKontenjan: 8")))
        self.assertFalse(s._role_candidates(self.page(1, "Meslek: Büro Personeli\nKontenjan: -3")))
        page = self.page(1, method="OCR_TESSERACT_TSV")
        page["mean_confidence"] = 89
        self.assertFalse(s._role_candidates(page))
        page["mean_confidence"] = 91
        self.assertEqual(s._role_candidates(page)[0]["method"], "OCR_TESSERACT_TSV")

    def test_province_cursor_persists_and_budget_not_failure(self):
        class Client:
            request_count = bytes_downloaded = 0
            def fetch(self, url):
                if not urlsplit(url).query:
                    return dict(ok=True, data="".join(group(i, 1 if i < 5 else None) for i in range(1, 9)).encode(),status=200)
                return dict(ok=False, status=0, error="RUN_BUDGET_EXHAUSTED")
        result = collect_iskur_portal(fetch_pdfs=False, client=Client(), require_complete_map=True)
        self.assertEqual(result["provinces_deferred"], 8)
        self.assertEqual(result["provinces_unavailable"], 0)
        self.assertEqual(result["provinces_unverified"], 81)
        self.assertFalse(result["complete"])
        self.assertTrue(s.load_queue(self.path).province_schedule[s.SOURCE_SLOT]["plate-16"]["last_success"])

    def test_older_plate_and_unknown_reserved(self):
        order = []
        class Client:
            request_count = bytes_downloaded = 0
            def fetch(self, url):
                if not urlsplit(url).query:
                    return dict(ok=True, data="".join(group(i, 1 if i < 7 else None) for i in range(1, 9)).encode(),status=200)
                order.append(parse_qs(urlsplit(url).query)["id"][0])
                return dict(ok=False,status=503,error="HTTP")
        prev = {"province_schedule": {"plate-01": {"last_attempt": NOW.isoformat()}}}
        collect_iskur_portal(fetch_pdfs=False, client=Client(), max_workers=1, previous_state=prev)
        self.assertEqual(order[:4], ["il2", "il3", "il4", "il7"])
        self.assertGreater(order.index("il1"), order.index("il6"))

    def test_canonical_self_alias_does_not_resurrect_old_campaign(self):
        a = {"id":"canonical","campaignId":"old","announcementEvent":"ORIGINAL_RECRUITMENT"}
        p = {"id":"p","announcementId":"canonical","campaignId":"old"}
        aa, pp, aliases, audit = enforce_referential_integrity([a],[p],alias_map={"old":"canonical"})
        self.assertEqual(audit["orphanReferencesBefore"],1)
        self.assertEqual(audit["orphanReferencesAfter"],0)
        self.assertEqual(aa[0]["campaignId"],"canonical")
        self.assertEqual(pp[0]["campaignId"],"canonical")
        self.assertEqual(aliases,{"old":"canonical"})
        self.assertEqual(_count_orphan_references(aa,pp,aliases)["total"],0)

    def test_no_duplicate_positions_from_multi_role_or_pending(self):
        for it in self.q.items.values():
            it.update(status="COMPLETED", total_pages=2, document_sha256="a"*64, page_evidence={
                "1": s._page_evidence({}, self.page(1)),
                "2": s._page_evidence({}, self.page(2, "Meslek: Tekniker\nKontenjan: 9"))})
        anns = {}
        s.merge_queue_listings(self.q, anns, set(), NOW)
        self.assertTrue(all("stage582PositionCandidates" not in a for a in anns.values()))

if __name__ == "__main__":
    unittest.main()
