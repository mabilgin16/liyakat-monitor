"""Stage 5.8.1 regression: synthetic HTTP shapes based on Run70 counts, not live HTML."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from datetime import timedelta
from urllib.parse import urlsplit, parse_qs
from urllib.error import HTTPError

import monitor_service as ms
from collector import stage58 as s
from collector.iskur_nationwide_adapter import (
    PROVINCE_NAMES, IskurHttpClient, collect_iskur_portal, discover_provinces_from_root_html,
)
from test_stage58 import NOW, Resp, pdf_bytes, fake_process


def group(i, count=None):
    slug = "bursa" if i == 16 else f"il{i}"
    return (f"<g ID='{slug}' data-plakakodu='{i:02d}' data-iladi='{PROVINCE_NAMES[i]}'"
            + (f" data-count='{count}'" if count is not None else "") + "></g>")


def row(id_, title="Bursa İnegöl Belediyesi Personel Hizmetleri Ltd. Şti."):
    return f"<TR data-file-url='/medya/{id_}/ilan.pdf' data-has-file='true'><td>31.12.2099 17:00</td><td>{title}</td></TR>"


class Run70Shape:
    def __init__(self):
        self.doc = pdf_bytes()
        self.reject_root = False
        self.calls = []

    def __call__(self, req, timeout=8):
        url = req.full_url
        self.calls.append(url)
        parsed = urlsplit(url)
        if parsed.path.endswith(".pdf"):
            if req.get_header("If-none-match"):
                raise HTTPError(url, 304, "", {}, None)
            return Resp(url, self.doc)
        memur = "kamu-memur" in parsed.path
        if not parsed.query:
            if self.reject_root:
                return Resp(url, b"<title>Request Rejected</title>The requested URL was rejected.")
            # 46/13 actual Run70 counts: this is a synthetic reconstruction, not captured HTML.
            present = ([16] + list(range(1, 13))) if memur else list(range(1, 47))
            return Resp(url, "".join(group(i, (1 if memur else 3) if i==16 else (2 if i==1 else 0)) for i in present).encode())
        slug = parse_qs(parsed.query)["id"][0]
        if slug == "il1":
            raise HTTPError(url, 503, "", {}, None)
        if slug == "bursa":
            return Resp(url, (row("memur") if memur else row("keles", "Bursa Keles SYDV")+row("inegol1")+row("inegol2")).encode())
        raise AssertionError(f"Unexpected request: {url}")


def scan(opener, **kw):
    return collect_iskur_portal(fetch_pdfs=False, require_complete_map=True,
                                client=IskurHttpClient(opener=opener, min_interval_seconds=0, max_retries=0), **kw)


class Stage581Tests(unittest.TestCase):
    def test_partial_46_13_maps_keep_bursa_and_exact_accounting(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/"state.json"
            q = s.load_queue(p)
            portal = Run70Shape()
            reports = s.sync_portals(q, NOW, portal)
            for sid, discovered in [(s.SOURCE_SLOT,46),("iskur_kamu_memur",13)]:
                report = reports[sid]
                self.assertTrue(report["ok"])
                self.assertFalse(report["complete"])
                self.assertEqual(report["provinces_discovered"], discovered)
                self.assertEqual(report["provinces_unverified"], 81-discovered)
                self.assertEqual(report["provinces_unavailable"], 1)
                self.assertEqual(report["provinces_verified_active"], 1)
                self.assertEqual(report["provinces_verified_empty"], discovered-2)
                self.assertEqual(sum(report["province_status_counts"].values()), 81)
                self.assertEqual(report["province_statuses"]["plate-16"]["status"], "CHECKED_WITH_LISTINGS")
                self.assertEqual(report["province_statuses"]["plate-81"]["status"], "UNKNOWN_MAP_MISSING")
            self.assertEqual(len(q.items), 4)
            self.assertEqual({x["listing"]["province"] for x in q.items.values()}, {"Bursa"})
            # Real persistent queue API, controlled OCR result; no raw text gets persisted.
            r1 = s.process_queue(q, NOW, portal, processor=fake_process, environment={})
            self.assertEqual(r1["pagesProcessed"], 4)
            q2 = s.load_queue(p)
            self.assertTrue(all(i["next_page"]==2 for i in q2.items.values()))
            portal.reject_root = True
            failed = s.sync_portals(q2, NOW+timedelta(minutes=30), portal)
            self.assertTrue(all(not r["ok"] and r["provinces_unavailable"]==81 for r in failed.values()))
            r2 = s.process_queue(q2, NOW+timedelta(minutes=30), portal, processor=fake_process, environment={})
            self.assertEqual(r2["completed_documents"], 4)
            self.assertEqual(r2["pagesProcessed"], 8)
            self.assertNotIn("test@example.com", (Path(tmp)/"stage58_document_queue.json").read_text())
            anns = {}
            s.merge_queue_listings(q2, anns, set(), NOW)
            self.assertEqual(len(anns), 4)
            self.assertTrue(all(a["totalQuota"] is None and a["kpssStatus"]=="UNKNOWN" and a["notifyPolicy"]=="NONE" for a in anns.values()))

    def test_blank_and_absent_count_not_empty_and_zero_explicit(self):
        def opener(req, timeout=8):
            url=req.full_url
            if not urlsplit(url).query:
                html=group(1,0)+group(2,"")+group(16)+group(34,1)+group(35,"NaN")
                return Resp(url,html.encode())
            slug=parse_qs(urlsplit(url).query)["id"][0]
            if slug=="bursa": return Resp(url,row("bursa").encode())
            if slug=="il34": return Resp(url,b"<title>Request Rejected</title>")
            if slug=="il35": return Resp(url,b"<div>No listing table</div>")
            return Resp(url,b"<html></html>")
        report=scan(opener)
        st=report["province_statuses"]
        self.assertEqual(st["plate-01"]["status"],"VERIFIED_EMPTY_FROM_MAP")
        self.assertEqual(st["plate-02"]["status"],"UNKNOWN_COUNT")
        self.assertEqual(st["plate-16"]["status"],"LISTINGS_FOUND_COUNT_UNKNOWN")
        self.assertEqual(st["plate-34"]["status"],"FAILED")
        self.assertEqual(st["plate-35"]["status"],"UNKNOWN_COUNT")
        self.assertEqual(len(report["items"]),1)
        self.assertEqual(report["provinces_verified_empty"],1)
        self.assertFalse(report["advertised_total_is_complete"])

    def test_child_map_explicit_zero_can_resolve_missing_root_count(self):
        def opener(req,timeout=8):
            url=req.full_url
            if not urlsplit(url).query:
                return Resp(url,(group(2)+group(16)).encode())
            slug=parse_qs(urlsplit(url).query)["id"][0]
            return Resp(url,(group(2,0) if slug=="il2" else group(16,1)+row("bursa")).encode())
        r=scan(opener)
        self.assertEqual(r["province_statuses"]["plate-02"]["status"],"VERIFIED_EMPTY")
        self.assertEqual(r["province_statuses"]["plate-16"]["status"],"CHECKED_WITH_LISTINGS")
        self.assertEqual(r["province_statuses"]["plate-16"]["count_evidence"],"CHILD_MAP")
        self.assertFalse(r["complete"])

    def test_identity_conflicts_and_unknown_catalog(self):
        p=discover_provinces_from_root_html(group(16,1)+group(16,2)+group(1,0)+
            "<g id='il2' data-plakakodu='2' data-iladi='Bursa' data-count='0'></g>")
        self.assertEqual([x["plate_code"] for x in p],[1])
        self.assertEqual(len(PROVINCE_NAMES),81)
        self.assertEqual(PROVINCE_NAMES[81],"Düzce")
        self.assertEqual(PROVINCE_NAMES[33],"Mersin")

    def test_valid_rows_survive_count_mismatch_invalid_document_rejected(self):
        def opener(req, timeout=8):
            url=req.full_url
            if not urlsplit(url).query: return Resp(url,group(16,3).encode())
            return Resp(url,(row("good")+row("good")+"""<tr data-has-file='true' data-file-url='https://evil.example/f.pdf'><td>31.12.2099</td><td>Bad</td></tr>""").encode())
        r=scan(opener)
        self.assertEqual(r["unique_announcements"],1)
        self.assertEqual(r["provinces_partial"],1)
        self.assertEqual(r["count_mismatches"][0]["observed_file_rows"],1)
        self.assertEqual(r["count_mismatches"][0]["observed_no_file_rows"],1)
        self.assertFalse(r["complete"])

    def test_redirect_to_root_cannot_invent_province_listing(self):
        def opener(req, timeout=8):
            url=req.full_url
            if not urlsplit(url).query: return Resp(url,group(16,1).encode())
            return Resp(url.split("?")[0],row("wrong").encode())
        r=scan(opener)
        self.assertEqual(r["items"],[])
        self.assertEqual(r["province_statuses"]["plate-16"]["error"],"PROVINCE_REDIRECT_MISMATCH")

    def test_actual_production_cycle_partial_map_and_native_pdf(self):
        # Optional actual Run70 signed artifact baseline; CI uses bundled v3.
        root=Path(__file__).resolve().parents[2]
        real=os.environ.get("STAGE581_RUN70_FIXTURE")
        baseline=Path(real)/"liyakat_snapshot_v12.json.gz" if real else root/"collector/data/liyakat_snapshot_v3.json.gz"
        original_hash=hashlib.sha256(baseline.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)
            schedule=p/"schedule.json"
            schedule.write_text(json.dumps({"sources":[{"id":s.SOURCE_SLOT,"endpoint":s.KURUM_DISI_ROOT_URL,"target_interval_minutes":30}]}))
            state=p/"state.json"
            if real:
                state.write_bytes((Path(real)/"monitor_state.json").read_bytes())
            out=p/"snapshot.gz"
            portal=Run70Shape()
            params=dict(schedule_path=schedule,state_path=state,baseline_snapshot_gz=baseline,output_snapshot_gz=out,
                        lock_path=p/"lock",summary_path=p/"summary.json",opener=portal,polite_delay_s=0)
            first=ms.run_collection_cycle(force=True,**params)
            self.assertEqual(first["status"],"COLLECTED_UPDATED",first)
            second=ms.run_collection_cycle(**params)
            snap=json.load(gzip.open(out,"rt",encoding="utf-8"))
            self.assertEqual(len([a for a in snap["announcements"] if a.get("stage58ListingOnly")]),4)
            self.assertEqual(len(snap["positions"]),1838)
            if real:
                old=json.load(gzip.open(baseline,"rt",encoding="utf-8"))
                self.assertTrue({a["id"] for a in old["announcements"]} <= {a["id"] for a in snap["announcements"]})
            self.assertEqual(sum(p.get("announcementId")=="osym_kpss_2026_2" for p in snap["positions"]),1822)
            self.assertEqual(second["due_sources"],0)
            q=s.load_queue(state)
            self.assertTrue(all(i["status"]=="COMPLETED" for i in q.items.values()))
            self.assertEqual(hashlib.sha256(baseline.read_bytes()).hexdigest(),original_hash)
            if real:
                print("RUN70_REPLAY:",json.dumps({"announcements":len(snap["announcements"]),"positions":len(snap["positions"]),
                   "orphanReferencesAfter":second["reconciliation_summary"].get("orphanReferencesAfter"),
                   "queueCompleted":len(q.items),"snapshotVersion":snap["snapshotVersion"]}))

if __name__=="__main__":
    unittest.main()
