"""Source routing and cache provenance regression; no external network."""
import gzip, io, json, tempfile, unittest
from pathlib import Path
from urllib.error import HTTPError
import monitor_service as ms
from collector.live_adapters import SOURCE_ADAPTER_CONFIGS
from test_stage62 import BASE

ROOT=Path(__file__).resolve().parents[1]
URL="https://www.osym.gov.tr/Duyurular/Index"
HTML='<a href="/kpss-20262-bazi-kamu-kurum-ve-kuruluslarinin-kadro-ve-pozisyonlarina-yerlestirme-sonuclari-aciklandi">28 Aralık 2026 KPSS-2026/2: Bazı Kamu Kurum ve Kuruluşlarının Kadro ve Pozisyonlarına Yerleştirme Sonuçları Açıklandı</a>'
class Response(io.BytesIO):
    status=200
    headers={"ETag":"new-route"}
    def __init__(self,body,url):
        super().__init__(body.encode());self.url=url
    def geturl(self):return self.url

class SourceRoutesTests(unittest.TestCase):
    def test_verified_routes_and_aliases(self):
        schedule={s["id"]:s["endpoint"] for s in json.loads((ROOT/"monitoring_schedule.json").read_text())["sources"]}
        self.assertEqual(len(schedule),31)
        for sid in ("osym","osym_amendments","osym_catalog","osym_historical_results"):
            self.assertEqual(schedule[sid],URL)
        for sid,url in {"osym":URL,"gsb":"https://gsb.gov.tr/tr/duyurular/",
                       "ticaret":"https://personel.ticaret.gov.tr/","afad":"https://www.afad.gov.tr/duyurular",
                       "ilan_gov_tr":"https://www.ilan.gov.tr/ilan/kategori/8/kamu-akademik-personel",
                       "kariyer_kapisi":"https://kariyerkapisi.gov.tr/isealim"}.items():
            self.assertEqual(schedule[sid],url)
            self.assertEqual(SOURCE_ADAPTER_CONFIGS[sid]["listing_url"],url)

    def test_new_route_does_not_reuse_old_etag_and_result_survives_304(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)
            (p/"schedule").write_text(json.dumps({"sources":[{"id":"osym","endpoint":URL,"target_interval_minutes":0}]}))
            (p/"state").write_text(json.dumps({"sources":{"osym":{"etag":"old-splash","official_notices_scanned_v1":True,"validator_endpoint":"https://www.osym.gov.tr/"}}}))
            calls=[]
            def opener(req,**kw):
                calls.append((req.full_url,req.get_header("If-none-match")))
                if len(calls)>1: raise HTTPError(URL,304,"unchanged",{},None)
                return Response(HTML,URL)
            args=dict(schedule_path=p/"schedule",state_path=p/"state",baseline_snapshot_gz=BASE,
                      output_snapshot_gz=p/"out.gz",lock_path=p/"lock",summary_path=p/"summary",
                      opener=opener,adapter_runner=lambda *a,**k:{"announcements":[],"positions":[]},
                      polite_delay_s=0,force=True)
            first=ms.run_collection_cycle(**args)
            second=ms.run_collection_cycle(**args)
            snap=json.load(gzip.open(p/"out.gz","rt"))
            self.assertEqual(calls,[(URL,None),(URL,"new-route")])
            self.assertEqual(snap["officialNotices"][0]["id"],"osym_result_2026_2")
            self.assertEqual(first["snapshot_version"],second["snapshot_version"])
            self.assertEqual(len(snap["positions"]),1838)

    def test_zero_results_and_unexpected_304_not_fresh(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td); url=SOURCE_ADAPTER_CONFIGS["kariyer_kapisi"]["listing_url"]
            (p/"schedule").write_text(json.dumps({"sources":[{"id":"kariyer_kapisi","endpoint":url,"target_interval_minutes":0}]}))
            calls=[]
            def opener(req,**kw):
                calls.append(req.get_header("If-none-match"))
                if len(calls)>1: raise HTTPError(url,304,"unchanged",{},None)
                return Response("<html>shell</html>",url)
            args=dict(schedule_path=p/"schedule",state_path=p/"state",baseline_snapshot_gz=BASE,
                      output_snapshot_gz=p/"out.gz",lock_path=p/"lock",summary_path=p/"summary",
                      opener=opener,adapter_runner=lambda *a,**k:{"announcements":[],"positions":[],
                          "accessibility_status":"VERIFIED_PUBLIC_SOURCE","position_import_capability":"LISTING_SHELL_OR_NO_ACTIVE_RECRUITMENT"},
                      polite_delay_s=0,force=True)
            for _ in range(2):
                ms.run_collection_cycle(**args)
                state=json.loads((p/"state").read_text())["sources"]["kariyer_kapisi"]
                self.assertTrue(state["stale"])
            self.assertEqual(calls,[None,None])
            self.assertEqual(state["last_error"],"UNEXPECTED_304_WITHOUT_ENDPOINT_BASELINE")
