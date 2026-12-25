"""Aşama 5.3: Canlı entegrasyon düzeltmeleri, Türkçe sayısal ayrıştırma,
20 tür deterministik sınıflandırma, tekilleştirme, tarih kökeni ve güvenlik testleri.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import manifest_verify as mv
import monitor_service as ms
import publish_snapshot as ps
from collector.classification import (
    ANNOUNCEMENT_TYPES,
    POSITION_CREATING_TYPES,
    classify_announcement,
    link_notice_to_original,
)
from collector.dedup_and_validation import (
    canonical_recruitment_key,
    canonical_source_id,
    detect_duplicate_announcements,
    normalize_canonical_url,
)
from collector.live_adapters import (
    _extract_tr_dates_detailed,
    classify_iskur_public_subcategory,
    collect_html_listing_adapter,
    extract_positions_from_announcement_text,
)
from collector.turkish_numbers import (
    extract_vacancy_candidates,
    parse_score_decimal,
    parse_turkish_integer_vacancy,
)


class _FakeResp:
    def __init__(self, url: str, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._url = url
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _gen_ephemeral_ec_p256(tmp: Path) -> tuple[Path, Path]:
    priv = tmp / "eph_priv.pem"
    pub = tmp / "eph_pub.pem"
    subprocess.run(
        ["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(priv)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["openssl", "ec", "-in", str(priv), "-pubout", "-out", str(pub)],
        check=True,
        capture_output=True,
    )
    return priv, pub


class Stage53TurkishNumberParsingTests(unittest.TestCase):
    def test_thousands_separators_never_truncated(self) -> None:
        for raw in ("8.939", "8 939", "8\u00a0939", "8\u202f939", "8\u2009939", "8,939", "8939"):
            parsed = parse_turkish_integer_vacancy(raw, context_after="sürekli işçi")
            self.assertEqual("INTEGER", parsed.kind, f"Failed for {raw!r}: {parsed}")
            self.assertEqual(8939, parsed.value, f"Truncated {raw!r} -> {parsed.value}")

    def test_decimal_scores_turkish_and_english(self) -> None:
        p_tr = parse_score_decimal("78,42516")
        p_en = parse_score_decimal("78.42516")
        self.assertEqual("DECIMAL", p_tr.kind)
        self.assertEqual("DECIMAL", p_en.kind)
        self.assertAlmostEqual(78.42516, float(p_tr.value or 0.0), places=5)
        self.assertAlmostEqual(78.42516, float(p_en.value or 0.0), places=5)
        self.assertEqual("REJECTED", parse_score_decimal("145,2").kind)
        self.assertEqual("AMBIGUOUS", parse_score_decimal("1.2.3").kind)

    def test_rejects_dates_doc_ids_scores_and_bare_years(self) -> None:
        self.assertEqual("REJECTED", parse_turkish_integer_vacancy("12.12.2026").kind)
        self.assertEqual("REJECTED", parse_turkish_integer_vacancy("129336", context_before="TR-").kind)
        self.assertEqual("REJECTED", parse_turkish_integer_vacancy("89,5", context_after="puan").kind)
        self.assertEqual("REJECTED", parse_turkish_integer_vacancy("1.250,50", context_after="TL").kind)
        self.assertEqual("REJECTED", parse_turkish_integer_vacancy("70", context_after="puan").kind)
        self.assertEqual("REJECTED", parse_turkish_integer_vacancy("2026", context_after="yılı").kind)
        self.assertEqual("AMBIGUOUS", parse_turkish_integer_vacancy("2026", context_after="duyuru").kind)
        self.assertEqual("AMBIGUOUS", parse_turkish_integer_vacancy("1.000", context_before="en az ").kind)

    def test_ministry_of_health_8939_regression_fixture(self) -> None:
        url = "https://yhgm.saglik.gov.tr/TR-129336/tasra-teskilati-hizmet-birimlerinde-istihdam-edilmek-uzere-8939-surekli-isci-alim-ilani.html"
        title = "Taşra Teşkilatı Hizmet Birimlerinde İstihdam Edilmek Üzere 8.939 Sürekli İşçi Alım İlanı"
        body = (
            f"Kaynak: {url} — Sağlık Bakanlığı taşra teşkilatında istihdam edilmek üzere "
            "8\u00a0939 sürekli işçi alımı yapılacaktır. Başvuru takvimi İŞKUR üzerinden ilan edilecektir."
        )
        cls = classify_announcement(title, body)
        self.assertIn(cls["announcement_type"], POSITION_CREATING_TYPES)

        positions = extract_positions_from_announcement_text(
            announcement_id="saglik_tr129336",
            source_id="saglik",
            institution_name="Sağlık Bakanlığı (YHGM)",
            title=title,
            body_text=body,
            source_url=url,
            default_category="SAGLIK_PERSONELI",
            announcement_type=cls["announcement_type"],
        )
        self.assertEqual(1, len(positions))
        self.assertEqual(8939, positions[0]["vacancyCount"])
        self.assertNotEqual(939, positions[0]["vacancyCount"])
        self.assertEqual("8.939", positions[0]["vacancyCountRaw"])
        self.assertEqual("ANNOUNCEMENT_TOTAL", positions[0]["vacancyCountScope"])

        cands = extract_vacancy_candidates(body)
        self.assertTrue(any(c["value"] == 8939 for c in cands))
        self.assertFalse(any(c["value"] == 129336 for c in cands))

    def test_multi_group_body_uses_position_count_scope(self) -> None:
        positions = extract_positions_from_announcement_text(
            announcement_id="multi_1",
            source_id="saglik",
            institution_name="Sağlık Bakanlığı",
            title="1.250 Sağlık Personeli Alım İlanı",
            body_text=(
                "750 Hemşire alımı lisans mezunları KPSS P3 puanı ile yapılacaktır. "
                "500 Ebe alımı önlisans mezunları KPSS P93 puanı ile yapılacaktır."
            ),
            source_url="https://yhgm.saglik.gov.tr/TR-999999/alim.html",
            default_category="SAGLIK_PERSONELI",
            announcement_type="APPLICATION_OPEN",
        )
        self.assertEqual(2, len(positions))
        self.assertEqual({750, 500}, {p["vacancyCount"] for p in positions})
        self.assertTrue(all(p["vacancyCountScope"] == "POSITION_COUNT" for p in positions))
        self.assertTrue(all(p["extractionStatus"] == "REQUIREMENTS_VERIFIED" for p in positions))


class Stage53ClassificationAndFalsePositiveFixturesTests(unittest.TestCase):
    def test_all_20_announcement_types_are_defined_and_reachable(self) -> None:
        self.assertEqual(20, len(ANNOUNCEMENT_TYPES))
        samples: list[tuple[str, str, str, str]] = [
            ("2026 Yılı 500 Sözleşmeli Personel Alım İlanı", "", "DATE_UNKNOWN", "NEW_RECRUITMENT"),
            ("2026 Yılı 500 Sözleşmeli Personel Alım İlanı", "", "ACTIVE", "APPLICATION_OPEN"),
            ("2026 Yılı 500 Sözleşmeli Personel Alım İlanı", "", "UPCOMING", "APPLICATION_UPCOMING"),
            ("2026 Yılı 500 Sözleşmeli Personel Alım İlanı", "", "CLOSED", "APPLICATION_CLOSED"),
            ("334 Sözleşmeli Personel Alımı Tercih İşlemleri Uzatıldı", "", "ACTIVE", "DEADLINE_EXTENSION"),
            ("Sözleşmeli Personel Alımı Düzeltme İlanı", "", "DATE_UNKNOWN", "CORRECTION_NOTICE"),
            ("Sözleşmeli Personel Alım İlanının İptal Duyurusu", "", "ACTIVE", "APPLICATION_CANCELLED"),
            ("Başvuru Değerlendirme Sonuçları Açıklandı", "", "DATE_UNKNOWN", "APPLICATION_RESULTS"),
            ("Yazılı Sınav Tarihi ve Giriş Belgeleri Duyurusu", "", "DATE_UNKNOWN", "EXAM_ANNOUNCEMENT"),
            ("Yazılı Sınav Sonuçları Açıklandı", "", "DATE_UNKNOWN", "EXAM_RESULTS"),
            ("Sözlü Sınav Duyurusu ve Mülakat Takvimi", "", "DATE_UNKNOWN", "INTERVIEW_ANNOUNCEMENT"),
            ("Mülakat Sonuçları Açıklandı", "", "DATE_UNKNOWN", "INTERVIEW_RESULTS"),
            ("16 Daimi İşçi Alımı Kura Duyurusu", "", "DATE_UNKNOWN", "LOTTERY_ANNOUNCEMENT"),
            ("16 Daimi İşçi Noter Kura Sonuçları Açıklandı", "", "DATE_UNKNOWN", "LOTTERY_RESULTS"),
            ("KPSS-2026/2 Yerleştirme Sonuçları ve Sayısal Bilgiler", "", "DATE_UNKNOWN", "FINAL_PLACEMENT_RESULTS"),
            ("Sözleşmeli Personel Alımı Yedek Aday Çağrısı", "", "DATE_UNKNOWN", "RESERVE_CANDIDATE_NOTICE"),
            ("Atamaya Esas Evrak Teslim Duyurusu", "", "DATE_UNKNOWN", "DOCUMENT_SUBMISSION_NOTICE"),
            ("Duyurular", "", "ACTIVE", "GENERAL_INFORMATION"),
            ("Personelimiz Son Yolculuğuna Uğurlandı", "", "ACTIVE", "UNRELATED_NEWS"),
            ("Kurumsal Mevzuat Notu Hakkında", "", "DATE_UNKNOWN", "UNKNOWN_REVIEW_REQUIRED"),
        ]
        seen = set()
        for title, body, lifecycle, expected in samples:
            res = classify_announcement(title, body, lifecycle_state=lifecycle)
            self.assertEqual(expected, res["announcement_type"], f"{title!r} ({lifecycle}) -> {res}")
            seen.add(res["announcement_type"])
        self.assertEqual(set(ANNOUNCEMENT_TYPES), seen)

    def test_egm_16_lottery_fixture_creates_zero_positions_and_links_original(self) -> None:
        title = "16 Daimi İşçi Alımı Kura Duyurusu"
        body = "Emniyet Genel Müdürlüğü 16 daimi işçi alımı noter kura çekimi tarihi ve yeri ilan edilmiştir."
        cls = classify_announcement(title, body, lifecycle_state="DATE_UNKNOWN")
        self.assertEqual("LOTTERY_ANNOUNCEMENT", cls["announcement_type"])
        self.assertFalse(cls["creates_new_position"])
        self.assertEqual("NONE", cls["notify_policy"])

        pos = extract_positions_from_announcement_text(
            "egm_lot_16", "egm", "Emniyet Genel Müdürlüğü", title, body,
            "https://www.egm.gov.tr/kura-16", "POLISLIK", announcement_type=cls["announcement_type"],
        )
        self.assertEqual([], pos)

        existing = [{
            "id": "egm_orig_16",
            "official_institution": "Emniyet Genel Müdürlüğü",
            "title": "16 Daimi İşçi Alım İlanı",
            "announcement_type": "APPLICATION_CLOSED",
        }]
        notice = {
            "id": "egm_lot_16",
            "official_institution": "Emniyet Genel Müdürlüğü",
            "title": title,
            "announcement_type": "LOTTERY_ANNOUNCEMENT",
        }
        self.assertEqual("egm_orig_16", link_notice_to_original(notice, existing))

    def test_cte_334_preference_extension_creates_zero_positions_and_links_original(self) -> None:
        title = "334 Sözleşmeli Personel Alımı Tercih Süresi Uzatıldı"
        cls = classify_announcement(title, "Adayların tercih işlemleri 28.12.2026 tarihine kadar uzatılmıştır.", lifecycle_state="ACTIVE")
        self.assertEqual("DEADLINE_EXTENSION", cls["announcement_type"])
        self.assertFalse(cls["creates_new_position"])
        self.assertEqual("UPDATE", cls["notify_policy"])

        pos = extract_positions_from_announcement_text(
            "cte_ext_334", "cte_adalet", "Adalet Bakanlığı CTE", title,
            "334 sözleşmeli personel tercih işlemleri uzatılmıştır.",
            "https://cte.adalet.gov.tr/ext-334", "SOZLESMELI_PERSONEL", announcement_type=cls["announcement_type"],
        )
        self.assertEqual([], pos)

        existing = [{
            "id": "cte_orig_334",
            "official_institution": "Adalet Bakanlığı CTE",
            "title": "334 Sözleşmeli Personel Alım İlanı",
            "announcement_type": "APPLICATION_OPEN",
        }]
        self.assertEqual(
            "cte_orig_334",
            link_notice_to_original(
                {"id": "cte_ext_334", "official_institution": "Adalet Bakanlığı CTE", "title": title, "announcement_type": "DEADLINE_EXTENSION"},
                existing,
            ),
        )

    def test_cte_funeral_news_is_excluded_from_dataset_and_notifications(self) -> None:
        cls_title = classify_announcement("Merhum Personelimiz Cenaze Namazı ve Başsağlığı Mesajı", "")
        self.assertEqual("UNRELATED_NEWS", cls_title["announcement_type"])
        self.assertEqual("NOT_APPLICABLE", cls_title["lifecycle_state"])
        self.assertEqual("NONE", cls_title["notify_policy"])
        self.assertFalse(cls_title["creates_new_position"])

        cls_body = classify_announcement(
            "Duyuru - Personelimiz Hakkında",
            "Kurum personelimiz vefat etmiştir, son yolculuğuna uğurlandı. Başsağlığı dileriz.",
        )
        self.assertEqual("UNRELATED_NEWS", cls_body["announcement_type"])

        listing_html = (
            '<html><body>'
            '<a href="/haber/cenaze-1">Merhum Personelimiz Son Yolculuğuna Uğurlandı</a>'
            '</body></html>'
        ).encode("utf-8")
        res = collect_html_listing_adapter(
            source_id="cte_adalet",
            institution_name="Adalet Bakanlığı CTE",
            listing_url="https://cte.adalet.gov.tr/",
            category="SOZLESMELI_PERSONEL",
            opener=lambda req, timeout=25: _FakeResp(req.full_url, listing_html),
        )
        self.assertEqual([], res["announcements"])
        self.assertEqual([], res["positions"])
        self.assertGreaterEqual(res["filtered_out"].get("UNRELATED_NEWS", 0), 1)


class Stage53DedupDateProvenanceAndIskurTests(unittest.TestCase):
    def test_osym_cross_adapter_dedup_and_url_normalization(self) -> None:
        self.assertEqual("osym", canonical_source_id("osym_amendments"))
        self.assertEqual(
            "https://osym.gov.tr/TR,123/kpss-2026-2.html",
            normalize_canonical_url("https://www.osym.gov.tr//TR,123/kpss-2026-2.html?utm_source=x&fbclid=y#top"),
        )
        a1 = {
            "id": "osym_1",
            "source_id": "osym",
            "official_institution": "ÖSYM",
            "title": "KPSS-2026/2 Bazı Kamu Kurum ve Kuruluşlarının Kadro ve Pozisyonlarına Yerleştirme",
            "announcement_type": "APPLICATION_OPEN",
            "official_announcement_url": "https://www.osym.gov.tr/TR,20262/kpss-2026-2.html",
            "original_publication_date_iso": "2026-12-17",
        }
        a2 = {
            "id": "osym_amendments_2",
            "source_id": "osym_amendments",
            "official_institution": "ÖSYM",
            "title": "KPSS-2026/2 Bazı Kamu Kurum ve Kuruluşlarının Kadro ve Pozisyonlarına Yerleştirme",
            "announcement_type": "APPLICATION_OPEN",
            "official_announcement_url": "https://osym.gov.tr/TR,20262/kpss-2026-2.html?utm_medium=feed",
            "original_publication_date_iso": None,
        }
        self.assertEqual(canonical_recruitment_key(a1), canonical_recruitment_key(a2))
        deduped, merges = detect_duplicate_announcements([a1, a2])
        self.assertEqual(1, len(deduped))
        self.assertEqual(1, len(merges))
        self.assertEqual({"osym", "osym_amendments"}, set(deduped[0]["source_ids"]))
        self.assertEqual(2, len(deduped[0]["source_references"]))
        self.assertEqual("2026-12-17", deduped[0]["original_publication_date_iso"])

    def test_persistent_canonical_dedup_index_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            schedule = t / "schedule.json"
            state = t / "state.json"
            base = t / "base.json.gz"
            out = t / "latest.json.gz"
            lock = t / "run.lock"
            summary = t / "summary.json"
            with gzip.open(base, "wt", encoding="utf-8") as f:
                json.dump({"schemaVersion": 1, "snapshotVersion": 3, "generatedAtIso": "2026-12-21T16:43:05+03:00", "announcements": [], "positions": []}, f)
            schedule.write_text(json.dumps({
                "sources": [
                    {"id": "osym", "endpoint": "https://www.osym.gov.tr/", "target_interval_minutes": 30, "stale_after_minutes": 120},
                    {"id": "osym_amendments", "endpoint": "https://www.osym.gov.tr/", "target_interval_minutes": 30, "stale_after_minutes": 120},
                ]
            }), encoding="utf-8")

            def fake_opener(req, timeout=25):
                return _FakeResp(req.full_url, b"<html>ok</html>", 200)

            def fake_adapter(source_id: str, **kwargs):
                return {
                    "source_id": source_id,
                    "status": "VERIFIED_PUBLIC_SOURCE",
                    "announcements": [{
                        "id": f"{source_id}_kpss_2026_2",
                        "source_id": source_id,
                        "official_institution": "ÖSYM",
                        "title": "KPSS-2026/2 Tercih Kılavuzu",
                        "announcement_type": "APPLICATION_OPEN",
                        "notify_policy": "OPPORTUNITY",
                        "lifecycle_state": "ACTIVE",
                        "official_announcement_url": f"https://www.osym.gov.tr/kpss-2026-2{'?utm_source=amend' if source_id == 'osym_amendments' else ''}",
                        "original_publication_date_iso": None,
                        "first_discovery_date_iso": "2026-12-23T10:00:00+03:00",
                    }],
                    "positions": [{
                        "id": "osym_kpss_2026_2_p1",
                        "announcementId": f"{source_id}_kpss_2026_2",
                        "sourceId": "osym",
                        "positionTitle": "Memur",
                        "vacancyCount": 1,
                        "requiredEducationLevels": ["LISANS"],
                        "requiredKpssScoreTypes": ["P3"],
                        "extractionStatus": "ELIGIBILITY_READY",
                    }],
                    "filtered_out": {},
                }

            r1 = ms.run_collection_cycle(
                schedule_path=schedule, state_path=state, baseline_snapshot_gz=base, output_snapshot_gz=out,
                lock_path=lock, summary_path=summary, opener=fake_opener, adapter_runner=fake_adapter,
                force=True, polite_delay_s=0.0,
            )
            r2 = ms.run_collection_cycle(
                schedule_path=schedule, state_path=state, baseline_snapshot_gz=base, output_snapshot_gz=out,
                lock_path=lock, summary_path=summary, opener=fake_opener, adapter_runner=fake_adapter,
                force=True, polite_delay_s=0.0,
            )
            self.assertEqual(1, r1["announcements_total"])
            self.assertEqual(1, r2["announcements_total"])
            self.assertEqual(1, r1["positions_total"])
            self.assertEqual(1, r2["positions_total"])
            self.assertFalse(r2["data_changed"])
            st_json = json.loads(state.read_text(encoding="utf-8"))
            self.assertIn("canonical_dedup_index", st_json)
            self.assertEqual(1, len(st_json["canonical_dedup_index"]))

    def test_unknown_dates_never_filled_with_discovery_time(self) -> None:
        d = _extract_tr_dates_detailed("Duyuru metninde herhangi bir tarih bilgisi bulunmamaktadır.", reference_date=date(2026, 12, 23))
        self.assertIsNone(d["publication_date_iso"])
        self.assertIsNone(d["application_start_date_iso"])
        self.assertIsNone(d["application_deadline_iso"])
        self.assertFalse(d["deadline_time_verified"])

    def test_iskur_kurum_disi_typ_iup_separation_and_unknown_kpss(self) -> None:
        typ = classify_iskur_public_subcategory("Belediye TYP Programı Katılımcı Alımı", "6 ay süreli toplum yararına program")
        iup = classify_iskur_public_subcategory("İl Müdürlüğü İUP İşgücü Uyum Programı", "")
        perm = classify_iskur_public_subcategory("Kamu Hastanesi 5 Sürekli İşçi Alım İlanı", "Başvurular İŞKUR üzerinden")
        self.assertIn("TYP_PROGRAM", typ["subcategories"])
        self.assertTrue(typ["is_typ_or_iup"])
        self.assertFalse(typ["is_permanent_public_employment"])
        self.assertIn("IUP_PROGRAM", iup["subcategories"])
        self.assertTrue(iup["is_typ_or_iup"])
        self.assertIn("PERMANENT_WORKER", perm["subcategories"])
        self.assertTrue(perm["is_permanent_public_employment"])
        self.assertEqual("UNKNOWN", perm["kpss_status"])


class Stage53SecurityHistoricalAndWorkflowTests(unittest.TestCase):
    def test_historical_archive_integrity_and_tamper_rejection(self) -> None:
        hist_path = ROOT / "data" / "liyakat_historical_v5.json.gzbin"
        if not hist_path.exists():
            self.skipTest("Historical archive not present")
        sha = hashlib.sha256(hist_path.read_bytes()).hexdigest()
        self.assertEqual("405f138da326c593435c0d73875c252617860f1f7261d4b5bf825de48795b803", sha)
        with gzip.open(hist_path, "rt", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(9, len(data["periods"]))
        self.assertEqual(10980, len(data["results"]))
        self.assertEqual(33, sum(1 for r in data["results"] if r.get("mn") is None))

        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            priv, pub = _gen_ephemeral_ec_p256(t)
            base = t / "snap.json.gz"
            dist = t / "dist"
            with gzip.open(base, "wt", encoding="utf-8") as f:
                json.dump({"schemaVersion": 1, "snapshotVersion": 3, "generatedAtIso": "2026-12-21T16:43:05+03:00", "announcements": [], "positions": []}, f)
            manifest = ps.build_publication_manifest(
                snapshot_gz=base,
                dist_dir=dist,
                repository="mabilgin16/liyakat-monitor",
                private_key_pem=priv.read_text(encoding="utf-8"),
            )
            self.assertEqual(sha, manifest["historicalSha256"])
            # Tamper copied historical file inside dist
            hist_in_dist = dist / "liyakat_historical_v5.json.gzbin"
            if hist_in_dist.exists():
                hist_in_dist.write_bytes(b"tampered")
                ok, errs = mv.verify_manifest_file(
                    manifest_path=dist / "manifest.json",
                    dist_dir=dist,
                    public_key_pem=pub.read_text(encoding="utf-8"),
                    require_signature=True,
                )
                self.assertFalse(ok)
                self.assertTrue(any("Historical archive SHA-256 mismatch" in e for e in errs))

    def test_workflow_uses_node24_sha_pinned_actions_and_approved_schedule(self) -> None:
        wf_path = ROOT.parent / ".github" / "workflows" / "liyakat-monitor.yml"
        if not wf_path.exists():
            self.skipTest("Workflow file not present")
        wf = wf_path.read_text(encoding="utf-8")
        self.assertIn("\n  schedule:\n", wf)
        self.assertIn("cron: '*/30 * * * *'", wf)
        self.assertIn("vars.LIYAKAT_AUTO_PUBLISH_ENABLED == 'true'", wf)
        self.assertIn("--require-signature", wf)
        self.assertIn("--require-signing-key", wf)
        self.assertIn("validate_only", wf)
        self.assertIn("publish_release", wf)
        self.assertIn("force_refresh", wf)
        uses_lines = re.findall(r"uses:\s*(actions/[^\s]+)", wf)
        self.assertGreaterEqual(len(uses_lines), 5)
        for ref in uses_lines:
            self.assertRegex(ref, r"^actions/[a-zA-Z0-9_/-]+@[0-9a-f]{40}$", f"Unpinned action: {ref}")


if __name__ == "__main__":
    unittest.main()
