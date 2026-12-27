"""Fixture-driven production monitor regression; no external HTTP or owner keys."""
import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import monitor_service as ms
from collector import stage58 as s
from collector.iskur_nationwide_adapter import SafeIskurRedirect, canonical_iskur_url, PROVINCE_NAMES
from collector.turkish_ocr_pipeline import process_pdf_document, probe_ocr_environment, OcrLimits
from publish_snapshot import build_publication_manifest, canonical_content_sha256
from manifest_verify import verify_manifest_file
from reconcile_stage5_4_1 import reconcile_snapshot_data

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)


def pdf_bytes(text="KPSS P93 en az 60 puan. Kamu personeli is ilanidir. Basvuru kosullari resmi ilanda belirtilmistir.", pages=2):
    """Small valid native PDF without third-party runtime fixtures."""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for _ in range(pages):
        pid = len(objs)+1
        kids.append(f"{pid} 0 R")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {pid+1} 0 R >>".encode())
        stream = f"BT /F1 11 Tf 30 700 Td ({text}) Tj ET".encode()
        objs.append(f"<< /Length {len(stream)} >>\nstream\n".encode()+stream+b"\nendstream")
    objs[1] = f"<< /Type /Pages /Count {pages} /Kids [{' '.join(kids)}] >>".encode()
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out.extend(f"{i} 0 obj\n".encode()+obj+b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(out)


class Resp(io.BytesIO):
    def __init__(self, url, data, status=200):
        super().__init__(data)
        self.url = url
        self.status = status
    def geturl(self):
        return self.url
    def info(self):
        return {"ETag": '"fixture1"'}


class FakePortal:
    def __init__(self):
        self.calls = []
        self.fail_child = False
        self.bad_map = False
        self.doc = pdf_bytes()
    def __call__(self, req, timeout=10):
        from urllib.error import HTTPError
        url = req.full_url
        self.calls.append(url)
        parsed = urlsplit(url)
        if parsed.path.endswith(".pdf"):
            if req.get_header("If-none-match") == '"fixture1"':
                raise HTTPError(url, 304, "", {}, None)
            return Resp(url, self.doc)
        memur = "kamu-memur" in parsed.path
        counts = 1 if memur else 2
        if not parsed.query:
            html = "".join(f'<g id="il{i}" data-plakakodu="{i}" data-iladi="{PROVINCE_NAMES[i]}" data-count="{counts if i==16 else 0}"></g>'
                           for i in range(1, 81 if self.bad_map else 82))
            return Resp(url, html.encode())
        if self.fail_child:
            raise HTTPError(url, 503, "", {}, None)
        # two documents, same employer and deadline
        media = ["memur"] if memur else ["abc", "def"]
        html = "".join(f'<tr data-has-file="true" data-file-url="/medya/{m}/ilan.pdf"><td>31.12.2099 17:00</td><td>Bursa Belediye Personel Hizmetleri Ltd Şti</td></tr>' for m in media)
        return Resp(url, html.encode())


def fake_process(data, **kw):
    n = kw["start_page"]
    return {"ok": True, "source_url": kw["source_url"], "sha256": hashlib.sha256(data).hexdigest(),
            "total_pages": 2, "pages_processed": 1, "document_type": "SCANNED_IMAGE_PDF",
            "mean_ocr_confidence": 90, "pages": [{"page_number": n, "ok": True, "method": "OCR_TESSERACT_TSV",
            "mean_confidence": 90, "text": "KPSS P93 en az 60 puan. 3 (üç) aday. Başvuru şartları. test@example.com", "lines": []}]}


class Stage58Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p = Path(self.tmp.name)
        self.q = s.load_queue(self.p/"state.json")
        self.portal = FakePortal()

    def test_two_81_province_maps_same_employer_distinct_docs(self):
        rp = s.sync_portals(self.q, NOW, self.portal)
        for portal in rp.values():
            self.assertEqual(portal["provinces_discovered"], 81)
            self.assertEqual(portal["provinces_verified_empty"], 80)
            self.assertTrue(portal["complete"])
        self.assertEqual(len(self.q.items), 3)
        anns = {}
        s.merge_queue_listings(self.q, anns, set(), NOW)
        reconciled, audit = reconcile_snapshot_data({"announcements": list(anns.values()), "positions": []}, now_iso=NOW.isoformat(), include_verified_campaigns=False)
        self.assertEqual(len(reconciled["announcements"]), 3)
        self.assertEqual(audit["orphanReferencesAfter"], 0)
        self.assertEqual(reconciled["positions"], [])
        for a in reconciled["announcements"]:
            self.assertEqual(a["campaignState"], "REVIEW_REQUIRED")
            self.assertEqual(a["applicationDeadlineIso"], "2099-12-31T17:00:00+03:00")
            self.assertIsNone(a["totalQuota"])
            self.assertIsNone(a["officialApplicationUrl"])
            self.assertEqual(a["kpssStatus"], "UNKNOWN")
        memur = next(a for a in reconciled["announcements"] if a["sourceId"] == "iskur_kamu_memur")
        self.assertEqual(memur["category"], "MEMUR_ALIMI")

    def test_every_active_province_is_requested(self):
        from collector.iskur_nationwide_adapter import IskurHttpClient, collect_iskur_portal
        calls = []
        def opener(req, timeout=8):
            parsed = urlsplit(req.full_url)
            calls.append(req.full_url)
            if not parsed.query:
                return Resp(req.full_url, "".join(f'<g id="il{i}" data-plakakodu="{i}" data-iladi="{PROVINCE_NAMES[i]}" data-count="1"></g>' for i in range(1, 82)).encode())
            from urllib.parse import parse_qs
            slug = parse_qs(parsed.query)["id"][0]
            return Resp(req.full_url, f'<tr data-has-file="true" data-file-url="/medya/{slug}/ilan.pdf"><td>31.12.2099</td><td>Kamu Kurumu {slug}</td></tr>'.encode())
        result = collect_iskur_portal(fetch_pdfs=False, require_complete_map=True,
                                      client=IskurHttpClient(opener=opener, min_interval_seconds=0))
        self.assertEqual(result["provinces_checked_http"], 81)
        self.assertEqual(result["unique_announcements"], 81)
        self.assertEqual(len(calls), 82)
        self.assertEqual(result["count_mismatches"], [])
    def test_partial_source_preserves_old_and_incomplete_map_not_success(self):
        s.sync_portals(self.q, NOW, self.portal)
        self.portal.fail_child = True
        r = s.sync_portals(self.q, NOW, self.portal)
        self.assertFalse(r[s.SOURCE_SLOT]["complete"])
        self.assertEqual(len(self.q.items), 3)
        self.portal.bad_map = True
        r = s.sync_portals(self.q, NOW, self.portal)
        self.assertTrue(r[s.SOURCE_SLOT]["ok"])
        self.assertFalse(r[s.SOURCE_SLOT]["complete"])
        self.assertEqual(r[s.SOURCE_SLOT]["error"], "PARTIAL_PROVINCE_COVERAGE")
        self.assertEqual(r[s.SOURCE_SLOT]["provinces_unverified"], 1)
        self.assertEqual(len(self.q.items), 3)

    def test_resume_queue_without_rescan_and_304_and_amended_sha(self):
        s.sync_portals(self.q, NOW, self.portal)
        s.process_queue(self.q, NOW, self.portal, processor=fake_process, environment={})
        restored = s.load_queue(self.p/"state.json")
        self.assertTrue(all(it["next_page"] == 2 for it in restored.items.values()))
        s.process_queue(restored, NOW+timedelta(minutes=30), self.portal, processor=fake_process, environment={})
        self.assertTrue(all(it["status"] == "COMPLETED" for it in restored.items.values()))
        self.assertNotIn("test@example.com", (self.p/"stage58_document_queue.json").read_text())
        self.assertEqual(len(restored.items), 3)
        past = NOW+timedelta(days=2)
        s.process_queue(restored, past, self.portal, processor=lambda *a,**k: self.fail("304 must skip OCR"), environment={})
        self.assertTrue(all(it["status"] == "COMPLETED" for it in restored.items.values()))
        self.portal.doc = pdf_bytes("Changed official document. New text. Application details are specified in the source.", 2)
        # Simulate server sending 200 for amended bytes.
        for it in restored.items.values():
            it["etag"] = None
        s.process_queue(restored, past+timedelta(days=2), self.portal, processor=fake_process, environment={})
        self.assertTrue(all(it["next_page"] == 2 and it["status"] == "PENDING_OCR" for it in restored.items.values()))
        self.assertTrue(all(len(it["page_evidence"]) == 1 for it in restored.items.values()))

    def test_queue_failed_page_is_not_complete_and_corruption_not_overwritten(self):
        s.sync_portals(self.q, NOW, self.portal)
        s.process_queue(self.q, NOW, self.portal, processor=lambda *a,**k: {"ok": False}, environment={})
        self.assertTrue(all(it["status"] == "RETRY_SCHEDULED" for it in self.q.items.values()))
        self.assertEqual(self.q.build_health_summary()["completed_documents"], 0)
        qp = self.p/"stage58_document_queue.json"
        qp.write_text("{", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            s.load_queue(self.p/"state.json")
        self.assertEqual(qp.read_text(), "{")

    def test_real_native_pdf_second_page(self):
        if not (shutil.which("pdfinfo") and shutil.which("pdftotext")):
            self.skipTest("Poppler not installed")
        r = process_pdf_document(pdf_bytes(), start_page=2, max_pages_override=1, env_probe={})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["pages"][0]["page_number"], 2)
        self.assertEqual(r["pages"][0]["method"], "NATIVE_TEXT")

    def test_turkish_ocr_real_scanned_pdf_or_explicit_skip(self):
        env = probe_ocr_environment()
        if not env["ocr_ready"]:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                self.fail("Production runner must have Turkish OCR dependencies")
            self.skipTest("Turkish tessdata / Poppler / Pillow absent")
        from PIL import Image, ImageDraw, ImageFont
        im = Image.new("RGB", (1400, 1000), "white")
        draw = ImageDraw.Draw(im)
        try:
            font = ImageFont.truetype("DejaVuSans.ttf", 40)
        except OSError:
            font = ImageFont.load_default(size=40)
        draw.multiline_text((80, 90), "Başvuru şartları\nÖnlisans mezunu olmak\nKPSS P93 en az 60 puan\nResmî ilan şartları", fill="black", font=font, spacing=25)
        b = io.BytesIO()
        im.save(b, format="PDF", resolution=150)
        r = process_pdf_document(b.getvalue(), env_probe=env, limits=OcrLimits(max_retries=0))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["ocr_pages"], 1)
        self.assertIn("KPSS", r["pages"][0]["text"].upper())

    def test_redirect_and_url_limits(self):
        self.assertIsNone(canonical_iskur_url("https://iskur.gov.tr.evil.test/foo.pdf"))
        self.assertIsNone(canonical_iskur_url("https://user@iskur.gov.tr/medya/a.pdf"))
        self.assertIsNone(canonical_iskur_url("https://iskur.gov.tr:444/medya/a.pdf"))
        self.assertIsNone(s.document_url("https://iskur.gov.tr/ilanlar/file.pdf"))
        import urllib.request, urllib.error
        with self.assertRaises(urllib.error.URLError):
            SafeIskurRedirect().redirect_request(urllib.request.Request("https://iskur.gov.tr"), None, 302, "", {}, "https://evil.example/x")

    def test_production_cycle_and_signed_manifest_no_fake_positions(self):
        if not all(shutil.which(t) for t in ("openssl", "pdfinfo", "pdftotext")):
            self.skipTest("openssl or Poppler unavailable")
        sch = self.p/"schedule.json"
        sch.write_text(json.dumps({"sources": [{"id": s.SOURCE_SLOT, "endpoint": s.KURUM_DISI_ROOT_URL, "target_interval_minutes": 30}]}))
        baseline = ROOT/"collector/data/liyakat_snapshot_v3.json.gz"
        state = self.p/"state.json"
        out = self.p/"snapshot.gz"
        params = dict(schedule_path=sch, state_path=state, baseline_snapshot_gz=baseline, output_snapshot_gz=out,
                      lock_path=self.p/"lock", summary_path=self.p/"summary.json", opener=self.portal, polite_delay_s=0)
        # Actual monitor + production page processor; HTTP fixture only.
        first = ms.run_collection_cycle(**params)
        second = ms.run_collection_cycle(**params)
        third = ms.run_collection_cycle(**params)
        self.assertEqual(first["status"], "COLLECTED_UPDATED")
        self.assertEqual(second["due_sources"], 0)
        self.assertEqual(third["status"], "COLLECTED_UNCHANGED")
        snap = json.load(gzip.open(out, "rt", encoding="utf-8"))
        self.assertEqual(len([a for a in snap["announcements"] if a.get("stage58ListingOnly")]), 3)
        self.assertEqual(len(snap["positions"]), 1838)
        self.assertEqual(sum(p.get("announcementId")=="osym_kpss_2026_2" for p in snap["positions"]), 1822)
        self.assertEqual(third["reconciliation_summary"]["orphanReferencesAfter"], 0)
        self.assertFalse(ms.detect_snapshot_changes({"announcements": [], "positions": []},
            {"announcements":[a for a in snap["announcements"] if a.get("stage58ListingOnly")],"positions":[]}))
        key = self.p/"ephemeral.pem"
        pub = self.p/"public.pem"
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(key)], check=True, capture_output=True)
        subprocess.run(["openssl", "ec", "-in", str(key), "-pubout", "-out", str(pub)], check=True, capture_output=True)
        dist = self.p/"dist"
        m = build_publication_manifest(snapshot_gz=out, dist_dir=dist, state_path=state, private_key_pem=key.read_text(), require_signing_key=True)
        ok, errors = verify_manifest_file(manifest_path=dist/"manifest.json", dist_dir=dist, public_key_pem=pub.read_text(), require_signature=True, expected_repo="mabilgin16/liyakat-monitor")
        self.assertTrue(ok, errors)
        self.assertEqual(m["counts"]["positions"], 1838)
        health = json.loads((dist/"health.json").read_text())
        self.assertEqual(health["stage58"]["documentQueue"]["completed_documents"], 3)
        self.assertEqual(hashlib.sha256((dist/"liyakat_historical_v5.json.gzbin").read_bytes()).hexdigest(),
                         "405f138da326c593435c0d73875c252617860f1f7261d4b5bf825de48795b803")
        with self.assertRaises(ValueError):
            build_publication_manifest(snapshot_gz=out, dist_dir=dist, require_signing_key=True)

    def test_workflow_guard_and_persistence(self):
        wf = (ROOT/".github/workflows/liyakat-monitor.yml").read_text()
        self.assertIn("github.ref == 'refs/heads/main'", wf)
        self.assertEqual(wf.count("collector/data/stage58_document_queue.json"), 2)
        self.assertIn("tesseract-ocr-tur", wf)
        self.assertIn("--require-signature", wf)
        self.assertIn("cron: '*/30 * * * *'", wf)


if __name__ == "__main__":
    unittest.main()
