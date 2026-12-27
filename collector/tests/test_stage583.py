"""EK-1 safety and real PDF regression (local fixtures are not deployed)."""
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from collector import stage58 as s
from collector.iskur_ek1_evidence import extract
from collector.turkish_ocr_pipeline import process_pdf_document, OcrLimits, probe_ocr_environment
from test_stage58 import NOW, FakePortal

class Stage583Tests(unittest.TestCase):
    def page(self, n, title="Uzman", quota=1):
        return dict(ok=True, page_number=n, method="OCR_TESSERACT_TSV", mean_confidence=80,
                    text="EK-1", ek1_candidates=[dict(title=title,quota=quota,page=n,method="OCR_EK1_LAYOUT")])

    def test_multi_page_review_only_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/"state.json"
            queue=s.load_queue(path)
            portal=FakePortal(); s.sync_portals(queue,NOW,portal)
            it=next(iter(queue.items.values()))
            it.update(status="PENDING_OCR",total_pages=2,document_sha256="a"*64,
                      page_evidence={"1":s._page_evidence({},self.page(1,"Büro Görevlisi",20))})
            queue.save(); queue=s.load_queue(path); it=queue.items[it["doc_key"]]
            rows={}; s.merge_queue_listings(queue,rows,set(),NOW)
            self.assertNotIn("stage583PositionCandidates",rows[it["doc_key"]])
            it["page_evidence"]["2"]=s._page_evidence({},self.page(2)); it["status"]="COMPLETED"
            rows={}; s.merge_queue_listings(queue,rows,set(),NOW)
            row=rows[it["doc_key"]]; self.assertEqual(sum(c["quota"] for c in row["stage583PositionCandidates"]),21)
            self.assertIsNone(row["totalQuota"]); self.assertEqual(row["notifyPolicy"],"NONE")
            self.assertEqual(row["verificationStatus"],"REVIEW_REQUIRED")
            from publish_snapshot import canonical_content_sha256
            from monitor_service import detect_snapshot_changes
            snap={"announcements":[row],"positions":[]}
            base={"announcements":[{k:v for k,v in row.items() if k!="stage583PositionCandidates"}],"positions":[]}
            self.assertNotEqual(canonical_content_sha256(snap),canonical_content_sha256(base))
            self.assertFalse(detect_snapshot_changes(base,snap))
            rows={}; s.merge_queue_listings(queue,rows,{it["doc_key"]},NOW)
            self.assertNotIn(it["doc_key"],rows)
            it["page_evidence"]["2"]=s._page_evidence({},self.page(2,"Büro Görevlisi",20))
            rows={}; s.merge_queue_listings(queue,rows,set(),NOW)
            self.assertNotIn("stage583PositionCandidates",rows[it["doc_key"]])

    def test_no_arbitrary_names_or_invalid_counts(self):
        for title,count in [("Ali Veli",2),("Uzman",True),("Uzman",-1),("Uzman",5001),("Uzman",2.5)]:
            self.assertFalse(s._page_evidence({},self.page(1,title,count))["ek1Candidates"])
        self.assertFalse(extract({"ok":True,"mean_confidence":90,"words":[],"page_number":1},False))

    def test_real_documents(self):
        folder=os.environ.get("LIYAKAT_STAGE583_FIXTURES")
        if not folder:self.skipTest("Set LIYAKAT_STAGE583_FIXTURES to the supplied PDF fixture directory")
        env=probe_ocr_environment()
        lang="tur" if env["tur_available"] else "eng"
        if not env["ocr_ready"]:
            if not (os.environ.get("LIYAKAT_STAGE583_ALLOW_ENG_TEST")=="1" and env["eng_available"]
                    and env["pdftoppm_available"] and env["pillow_available"]):
                self.fail("Turkish OCR unavailable; explicit local English-model diagnostic override required")
            env={**env,"ocr_ready":True}
        expected={
            "ilan.pdf":("7d49806024b52917225ea20a08d1b5308c763709e82fd09259d323d4940c930b",[("Büro Görevlisi",20),("Uzman",1)]),
            "aydın-bueyuekşehir-belediyesi-personel-aş-28122026.pdf":("732c3c3c8602e70dd2a27e0e69a2bdfbb222dcc2125c588baf8ef319fb3a385e",[("Elektrik Teknikeri",1)]),
            "dernekpazari.pdf":("19acfb6920ab44c1081a68abadbe6ee17fd3b3afabd20a4df0ac961e667f7970",[("Temizlik Görevlisi (Yaşlı, Engelli)",2)])}
        actual=[]
        for name,(digest,target) in expected.items():
            data=(Path(folder)/name).read_bytes(); self.assertEqual(hashlib.sha256(data).hexdigest(),digest)
            r=process_pdf_document(data,env_probe=env,lang_primary=lang,lang_fallback=lang,
                                  limits=OcrLimits(max_retries=0,page_timeout_seconds=18,total_timeout_seconds=85))
            got=[(c["title"],c["quota"]) for p in r["pages"] for c in s._page_evidence({},p)["ek1Candidates"]]
            self.assertEqual(got,target,name); actual.extend(got)
        self.assertEqual(len(actual),4); self.assertEqual(sum(x[1] for x in actual),24)

if __name__=="__main__":unittest.main()
