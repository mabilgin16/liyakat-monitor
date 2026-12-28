"""Stage 5.8.5 evidence aggregation, with opt-in original PDF regression."""
import unittest, json, os, hashlib, tempfile
from pathlib import Path
from collector import stage58 as s
from collector.iskur_form_review import page_features, group_document
from collector.turkish_ocr_pipeline import process_pdf_document, probe_ocr_environment, OcrLimits
from test_stage58 import FakePortal, NOW

def evidence(n,text,title=None,quota=1):
    candidates=[dict(title=title,quota=quota,page=n,method="OCR_EK1_LAYOUT")] if title else []
    return s._page_evidence({},dict(ok=True,page_number=n,text=text,method="OCR_TESSERACT_TSV",mean_confidence=85,ek1_candidates=candidates))

class Stage585Tests(unittest.TestCase):
    def test_distinct_gender_and_continuations(self):
        a="EK-1 Kurum Adı: Cizre\n1) Vatandaş olmak\n2) Cinsiyeti Kadın olmak\n3) Cizre ilçeleri nüfusuna kayıtlı olmak veya son 6 aydır Cizre ilçesinde ikamet ediyor olmak.\n9 asil ile 10 yedek"
        b="4) Lise mezunu olmak\nAdı Soyadı:"
        it=dict(total_pages=5,status="COMPLETED",listing={"officialInstitution":"Cizre SYDV"},page_evidence={
            "1":evidence(1,"Yazımız ekinde. Gereğini rica ederim."),
            "2":evidence(2,a,"Temizlik Görevlisi",9),"3":evidence(3,b),
            "4":evidence(4,a.replace("Kadın","Erkek"),"Temizlik Görevlisi",9),"5":evidence(5,b)})
        rows,unassigned=group_document(it,s.safe_ek1_candidates)
        self.assertEqual(unassigned,[])
        self.assertEqual([r["pages"] for r in rows],[[2,3],[4,5]])
        self.assertEqual([r["genderCandidate"] for r in rows],["FEMALE","MALE"])
        self.assertEqual([r["quotaForReview"] for r in rows],[9,9])
        self.assertEqual(rows[0]["residenceCandidate"]["mode"],"REGISTRATION_OR_RESIDENCE")
        self.assertEqual(rows[0]["reserveQuotaCandidate"],10)
        it["page_evidence"].pop("3"); rows,unassigned=group_document(it,s.safe_ek1_candidates)
        self.assertEqual(unassigned,[3]);self.assertTrue(all(r["quotaForReview"] is None for r in rows))
    def test_conflict_and_no_address_inference(self):
        it=dict(total_pages=2,status="COMPLETED",listing={"officialInstitution":"Serinhisar SYDV"},page_evidence={
            "1":evidence(1,"EK-1 Kurum Adı: Serinhisar\n1) Kadın olmak","Temizlik Görevlisi",2),
            "2":evidence(2,"2) Son 1 yıl Serinhisar ilçesi sınırları içerisinde ikamet ediyor olmak\n1 asil 1 yedek\nAdı Soyadı:")})
        row=group_document(it,s.safe_ek1_candidates)[0][0]
        self.assertEqual((row["primaryQuotaCandidate"],row["reserveQuotaCandidate"]),(1,1))
        self.assertTrue(row["quotaConflict"]);self.assertIsNone(row["quotaForReview"])
        self.assertEqual(row["residenceCandidate"]["minimumMonths"],12)
        self.assertEqual(page_features({"text":"Başvuru adresi: Serinhisar ilçesi. 6 ay deneyim."})["residence"],[])
    def test_no_cross_page_new_form_or_duplicate(self):
        a="EK-1 Kurum Adı: Cizre\n1) Erkek olmak"
        it=dict(total_pages=3,status="COMPLETED",listing={"officialInstitution":"Cizre"},page_evidence={
            "1":evidence(1,a,"Şoför",3),"2":evidence(2,a),"3":evidence(3,a,"Şoför",3)})
        rows,unassigned=group_document(it,s.safe_ek1_candidates)
        self.assertEqual(unassigned,[2]); self.assertTrue(all(r["identityConflict"] for r in rows))
        self.assertTrue(all(r["quotaForReview"] is None for r in rows))
    def test_queue_persistence_and_no_public_promotion(self):
        with tempfile.TemporaryDirectory() as td:
            q=s.load_queue(Path(td)/"state.json");s.sync_portals(q,NOW,FakePortal())
            it=next(iter(q.items.values())); it.update(total_pages=2,status="PENDING_OCR",document_sha256="b"*64,page_evidence={"1":evidence(1,"EK-1 Kurum Adı: Bursa\n1) Kadın olmak","Temizlik Görevlisi",1)})
            q.save();q=s.load_queue(Path(td)/"state.json")
            rp=s.build_document_review_report(q);self.assertEqual(rp["candidateCount"],1);self.assertIsNone(rp["candidates"][0]["quotaForReview"])
            rows={};s.merge_queue_listings(q,rows,set(),NOW)
            self.assertTrue(all(x["totalQuota"] is None and x["notifyPolicy"]=="NONE" for x in rows.values()))
            self.assertNotIn("raw",json.dumps(q.items))
    def test_explicit_line_fallback_requires_label_and_confident_digit(self):
        from collector.iskur_ek1_evidence import structural_form, extract_labeled_line
        line="Meslek Adı: Şoför (Otomobil-Kamyonet) Açık İş Sayısı: 3"
        text="İLAN FORMU\nKurum Adı: Vakıf\n"+line+"\nNiteliği: Geçici\nBaşvuru Tarihleri:"
        self.assertTrue(structural_form(text))
        self.assertFalse(structural_form("Yazımız ekinde İlan Formu ve 3 Şoför"))
        page=dict(ok=True,page_number=6,mean_confidence=80,lines=[dict(text=line,mean_conf=80,bbox=[0,0,200,20])],words=[dict(text="3",conf=90,bbox=[180,1,190,19])])
        self.assertEqual(extract_labeled_line(page,True)[0]["quota"],3)
        page["words"][0]["conf"]=40
        self.assertFalse(extract_labeled_line(page,True))
        self.assertFalse(extract_labeled_line(page,False))

    def test_original_pdf_regression(self):
        folder=os.environ.get("LIYAKAT_STAGE585_FIXTURES")
        if not folder:self.skipTest("Set LIYAKAT_STAGE585_FIXTURES to package fixtures")
        path=Path(folder); v20=json.loads((path/"v20-listings.json").read_text())
        listings={a["documentSha256"]:a for a in v20["announcements"]}
        env=probe_ocr_environment();lang="tur"
        if not env["ocr_ready"]:
            if os.environ.get("LIYAKAT_STAGE585_ALLOW_ENG_TEST")!="1" or not all(env.get(k) for k in ("eng_available","pdftoppm_available","pillow_available")):
                self.fail("Turkish OCR unavailable; explicit English fallback diagnostic only")
            env={**env,"ocr_ready":True};lang="eng"
        expected={
            "osmaneli":([("FEMALE",1,[1,2],6,"RESIDENCE",None,None,False)],2),
            "denizli":([("FEMALE",2,[1,2],12,"RESIDENCE",1,1,True)],2),
            "cizre":([("FEMALE",9,[2,3],6,"REGISTRATION_OR_RESIDENCE",9,10,False),("MALE",9,[4,5],6,"REGISTRATION_OR_RESIDENCE",9,10,False),("MALE",3,[6,7],6,"REGISTRATION_OR_RESIDENCE",3,5,False)],7)}
        for file in sorted(path.glob("*.pdf")):
            key=file.name.split("-")[0]; data=file.read_bytes(); digest=hashlib.sha256(data).hexdigest()
            self.assertIn(digest,listings); listing=listings[digest]
            exp,total=expected[key]
            ev={}
            # Same bounded consecutive page batches as production queue.
            for start in range(1,total+1,3):
                r=process_pdf_document(data,env_probe=env,lang_primary=lang,lang_fallback=lang,
                         start_page=start,max_pages_override=3,limits=OcrLimits(max_pages_per_batch=3,max_retries=0,page_timeout_seconds=18,total_timeout_seconds=85))
                self.assertEqual(r["total_pages"],total)
                for p in r["pages"]:
                    self.assertTrue(p["ok"],(file.name,p["page_number"]))
                    ev[str(p["page_number"])]=s._page_evidence({},p)
            self.assertEqual(len(ev),total)
            rows,unassigned=group_document(dict(total_pages=total,status="COMPLETED",listing=listing,page_evidence=ev),s.safe_ek1_candidates)
            got=[(x["genderCandidate"],x["advertisedOpenQuota"],x["pages"],(x["residenceCandidate"] or {}).get("minimumMonths"),(x["residenceCandidate"] or {}).get("mode"),x["primaryQuotaCandidate"],x["reserveQuotaCandidate"],x["quotaConflict"]) for x in rows]
            self.assertEqual(got,exp,(file.name,unassigned))
            self.assertEqual(unassigned,[])
            if key=="cizre":
                self.assertEqual(rows[-1]["title"],"Şoför")
                self.assertTrue(rows[-1]["driverLicenceBCandidate"])
                self.assertTrue(rows[-1]["manualVehicleCandidate"])
                self.assertEqual(rows[-1]["driverLicenceYearsCandidate"],3)
