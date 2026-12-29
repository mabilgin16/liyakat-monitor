"""Reconstructed public SBB timeline markup observed 2026-12-30; no live network."""
import gzip
import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from collector.sbb_adapter import ROOT, SOURCE, TZ, parse_sbb_listing, is_sbb_listing
from collector.live_adapters import run_source_adapter
from reconcile_stage5_4_1 import reconcile_snapshot_data
from publish_snapshot import canonical_content_sha256
import monitor_service as ms

NOW = datetime(2026,12,30,12,tzinfo=TZ)
BASE = Path(__file__).resolve().parents[1]/"data/liyakat_snapshot_v3.json.gz"

def row(inst, title, dates, code):
    return f'<a class="xx " target="_blank" href="ilanDetay.aspx?kod={code}"><div><img class="limg2" src="./ilan_dosyalar/logolar/28.png#30.12.2026 00:00:00"><p class="alt_p1">{inst}</p><p class="alt_p2">{title}<em style="color: #ff3d00"> {dates} </em></p></div></a>'

def group(day, month, rows):
    return f'<li><time class="cbp_tmtime"><h4>{day}</h4><h3> {month}</h3></time><div class="cbp_tmlabel animated fadeInUp">{rows}</div></li>'

def html(rot="abc", count=5):
    tc=row("TİCARET BAKANLIĞI","245 PERSONEL ALACAK","( 11 Ocak - 22 Ocak)",rot+"12345678")
    b=row("BURSA BÜYÜKŞEHİR BELEDİYE BAŞKANLIĞI","90 MEMUR ALACAK","( 4 Ocak - 8 Ocak)",rot+"12345679")
    k=row("KIYI EMNİYETİ GENEL MÜDÜRLÜĞÜ","48 SüREKLİ İŞÇİ ALACAK","( 28 Aralık - 4 Ocak)",rot+"12345670")
    k2=k.replace(rot+"12345670",rot+"12345671")
    c=row("TEKİRDAĞ NAMIK KEMAL ÜNİVERSİTESİ","AKADEMİK PERSONEL ALIM İLANI İPTAL METNİ","( 30 Aralık - 30 Aralık)",rot+"12345672")
    return f'<div id="ContentColumn"><h2><span id="lb_header">TÜM İLANLAR</span><span id="lb_ilansayi">{count} ilan</span></h2><div id="manset">{tc}</div><ul id="nav2">{group(30,"Aralık",tc+c)}{group(28,"Aralık",k+k2)}{group(30,"Kasım",b)}</ul></div>'

class Response(io.BytesIO):
    status=200
    headers={"ETag":"unchanged"}
    def geturl(self): return ROOT

class SbbTests(unittest.TestCase):
    def test_observed_markup_dates_and_rotating_codes(self):
        a=parse_sbb_listing(html(),NOW)
        b=parse_sbb_listing(html("xyz"),NOW)
        self.assertEqual(a,b)
        self.assertEqual(a["coverage"],dict(complete=True,expectedListings=5,parsedRows=5,acceptedRows=5,uniqueListingGroups=4,indistinguishableRows=1,rejectedRows=0))
        rows={r["officialInstitution"]:r for r in a["announcements"]}
        self.assertEqual(rows["TİCARET BAKANLIĞI"]["applicationDeadlineIso"],"2027-01-22")
        self.assertEqual(rows["BURSA BÜYÜKŞEHİR BELEDİYE BAŞKANLIĞI"]["publicationDateIso"],"2026-11-30")
        self.assertEqual(rows["KIYI EMNİYETİ GENEL MÜDÜRLÜĞÜ"]["sbbListingEvidence"]["indistinguishableRows"],2)
        self.assertEqual(rows["KIYI EMNİYETİ GENEL MÜDÜRLÜĞÜ"]["category"],"SUREKLI_ISCI")
        self.assertEqual(rows["BURSA BÜYÜKŞEHİR BELEDİYE BAŞKANLIĞI"]["category"],"MEMUR_ALIMI")
        self.assertTrue(rows["TEKİRDAĞ NAMIK KEMAL ÜNİVERSİTESİ"]["isCancelled"])
        for r in rows.values():
            self.assertTrue(is_sbb_listing(r))
            self.assertIsNone(r["totalQuota"])
            self.assertEqual(r["officialAnnouncementUrl"],ROOT)
            self.assertEqual(r["verificationStatus"],"REVIEW_REQUIRED")
            self.assertFalse(r["deadlineTimeVerified"])
        self.assertFalse(a["positions"])

    def test_full_size_no_40_limit(self):
        rows="".join(row("KURUM "+str(i),"PERSONEL ALACAK","( 30 Aralık - 5 Ocak)",f"abcdefgh{i:04d}") for i in range(188))
        fixture='<div id="ContentColumn"><span id="lb_header">TÜM İLANLAR</span><span id="lb_ilansayi">188 ilan</span><ul id="nav2">'+group(30,"Aralık",rows)+'</ul></div>'
        result=run_source_adapter(SOURCE,opener=lambda *a,**kw:Response(fixture.encode()),max_items=40,reference_date=NOW.date())
        self.assertTrue(result["coverage"]["complete"])
        self.assertEqual(len(result["announcements"]),188)

    def test_partial_malformed_and_untrusted_href(self):
        for bad in (html(count=188),html().replace('href="ilanDetay.aspx?', 'href="https://evil.test/ilanDetay.aspx?'),html().replace('TÜM İLANLAR','BAŞKA KATEGORİ'),"<html>403</html>"):
            self.assertFalse(parse_sbb_listing(bad,NOW)["coverage"]["complete"])
        self.assertEqual(len(parse_sbb_listing(html(count=188),NOW)["announcements"]),4)
        self.assertFalse(parse_sbb_listing(html().replace('href="ilanDetay.aspx?', 'href="https://evil.test/ilanDetay.aspx?'),NOW)["announcements"])

    def test_reconciliation_preserves_all_groups(self):
        a=parse_sbb_listing(html(),NOW)
        snap,report=reconcile_snapshot_data({"announcements":a["announcements"],"positions":[]},now_iso=NOW.isoformat(),include_verified_campaigns=False)
        self.assertEqual(len(snap["announcements"]),4)
        self.assertEqual(report["orphanReferencesAfter"],0)
        self.assertEqual(snap["positions"],[])
        self.assertTrue(all(is_sbb_listing(r) and r["campaignState"]=="REVIEW_REQUIRED" for r in snap["announcements"]))

    def test_production_cycle_partial_304_403_and_no_churn(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)
            (p/"schedule").write_text(json.dumps({"sources":[{"id":SOURCE,"endpoint":ROOT,"target_interval_minutes":0}]}))
            (p/"state").write_text(json.dumps({"sources":{SOURCE:{"etag":"old","stale":True}}}))
            payload=[html(),html("xyz"),html(count=188),304,403]
            calls=[]
            def open_fn(req,**kw):
                calls.append(req.get_header("If-none-match"))
                value=payload.pop(0)
                if isinstance(value,int): raise HTTPError(ROOT,value,"test",{},None)
                return Response(value.encode())
            cfg=dict(schedule_path=p/"schedule",state_path=p/"state",baseline_snapshot_gz=BASE,output_snapshot_gz=p/"out.gz",lock_path=p/"lock",summary_path=p/"summary",opener=open_fn,polite_delay_s=0,force=True)
            with patch.object(ms,"now_istanbul_iso",return_value=NOW.isoformat()),patch.object(ms,"datetime",wraps=datetime) as dt:
                dt.now.return_value=NOW
                first=ms.run_collection_cycle(**cfg)
                base=json.load(gzip.open(BASE,"rt"))
                snap=json.load(gzip.open(p/"out.gz","rt"))
                self.assertEqual(len([a for a in snap["announcements"] if is_sbb_listing(a)]),4)
                self.assertEqual(len(snap["positions"]),1838)
                self.assertFalse(any(p["announcementId"].startswith(SOURCE) for p in snap["positions"]))
                sha=canonical_content_sha256(snap)
                for i in range(4):
                    second=ms.run_collection_cycle(**cfg)
                    state=json.loads((p/"state").read_text())["sources"][SOURCE]
                    self.assertEqual(second["snapshot_version"],first["snapshot_version"])
                    self.assertEqual(canonical_content_sha256(json.load(gzip.open(p/"out.gz","rt"))),sha)
                    self.assertEqual(state["stale"],i>0)
                self.assertEqual(state["accessibility_status"],"ACCESS_RESTRICTED")
                self.assertEqual(calls,[None]*5)
