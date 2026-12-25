"""Aşama 5.2 uçtan uca üretim hazırlık ve gerileme testleri."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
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
from collector.live_adapters import (
    _extract_tr_dates_detailed,
    classify_listing_kind,
    extract_positions_from_announcement_text,
)


def _generate_ephemeral_ec_p256_pair(tmp: Path) -> tuple[Path, Path]:
    priv = tmp / "ephemeral_priv.pem"
    pub = tmp / "ephemeral_pub.pem"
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


class _FakeHttpResponse:
    def __init__(self, url: str, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._url = url
        self._body = body
        self.status = status
        self.headers = headers or {}
        self._buf = io.BytesIO(body)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class Stage52EndToEndTests(unittest.TestCase):
    def _make_base_snapshot(self, path: Path, version: int = 3) -> None:
        snap = {
            "schemaVersion": 1,
            "snapshotVersion": version,
            "generatedAtIso": "2026-12-21T16:43:05+03:00",
            "timezone": "Europe/Istanbul",
            "announcements": [
                {
                    "id": "osym_base_1",
                    "sourceId": "osym",
                    "officialInstitution": "ÖSYM",
                    "title": "KPSS-2026/2 Merkezî Yerleştirme",
                    "category": "MERKEZI_YERLESTIRME",
                    "lifecycleState": "ACTIVE",
                    "applicationDeadlineIso": "2026-12-24T23:59:00+03:00",
                    "deadlineTimeVerified": True,
                    "verificationStatus": "VERIFIED",
                    "lastVerifiedIso": "2026-12-21T16:43:05+03:00",
                    "revisionNumber": 1,
                    "isCancelled": False,
                    "isTestData": False,
                }
            ],
            "positions": [
                {
                    "id": "osym_base_1_p1",
                    "announcementId": "osym_base_1",
                    "sourceId": "osym",
                    "positionTitle": "Memur",
                    "vacancyCount": 5,
                    "requiredEducationLevels": ["LISANS"],
                    "requiredKpssScoreTypes": ["P3"],
                    "qualificationCodes": ["4001"],
                    "extractionStatus": "ELIGIBILITY_READY",
                    "revisionNumber": 1,
                    "isCancelled": False,
                    "isTestData": False,
                }
            ],
            "qualificationCodes": [],
            "graduationPrograms": [],
            "sourceDocuments": [],
        }
        with gzip.open(path, "wt", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)

    def _make_schedule(self, path: Path, sources: list[dict]) -> None:
        path.write_text(json.dumps({"sources": sources}, ensure_ascii=False), encoding="utf-8")

    def test_noise_filtering_and_deadline_time_accuracy(self) -> None:
        self.assertEqual("PROCUREMENT_TENDER", classify_listing_kind("DNS GÜVENLİK ÇÖZÜMÜ ALIMI SONUÇ İLANI"))
        self.assertEqual("GENERAL_NEWS", classify_listing_kind("Şehidimiz Dualarla Son Yolculuğuna Uğurlandı"))
        self.assertEqual("INTERNAL_PROMOTION", classify_listing_kind("2026 Yılı Görevde Yükselme ve Unvan Değişikliği Duyurusu"))
        self.assertEqual("EXAM_OR_RESULT", classify_listing_kind("Sözleşmeli Personel Alımı Yerleştirme Sonuçları Açıklandı"))
        self.assertEqual("NAVIGATION_NOISE", classify_listing_kind("Duyurular"))
        self.assertEqual("RECRUITMENT_ANNOUNCEMENT", classify_listing_kind("334 Sözleşmeli Personel Alımı Duyurusu"))

        # DD.MM tarihi saat olarak yorumlanmamalı, saat kanıtı yoksa uydurulmamalı
        d_no_time = _extract_tr_dates_detailed(
            "06.11.2026 tarihine kadar başvuru yapılabilir.",
            reference_date=date(2026, 10, 20),
        )
        self.assertEqual("2026-11-06", d_no_time["application_deadline_iso"])
        self.assertFalse(d_no_time["deadline_time_verified"])

        d_with_time = _extract_tr_dates_detailed(
            "Başvurular 24.12.2026 saat 23:59'a kadar kabul edilecektir.",
            reference_date=date(2026, 12, 17),
        )
        self.assertEqual("2026-12-24T23:59:00+03:00", d_with_time["application_deadline_iso"])
        self.assertTrue(d_with_time["deadline_time_verified"])

    def test_position_extraction_rejects_year_as_vacancy_and_substring_false_positives(self) -> None:
        # "2026 Yılı Sözleşmeli Mühendis" -> 2026 kontenjan olmamalı
        pos_year = extract_positions_from_announcement_text(
            "a1", "adalet", "Adalet Bakanlığı", "2026 Yılı Sözleşmeli Mühendis Alımı", "", "https://pgm.adalet.gov.tr/1", "SOZLESMELI_PERSONEL"
        )
        self.assertEqual([], pos_year)

        # "ebediyete" -> "Ebe" eşleşmemeli
        pos_news = extract_positions_from_announcement_text(
            "a2", "diyanet", "Diyanet", "2026 Yılı Duyurusu", "Şehidimiz Dualarla Ebediyete Uğurlandı", "https://www.diyanet.gov.tr/1", "SOZLESMELI_PERSONEL"
        )
        self.assertEqual([], pos_news)

        # Gerçek ilan: "12 Sözleşmeli Bilişim Personeli" (lisans + KPSS P3)
        pos_real = extract_positions_from_announcement_text(
            "a3",
            "adalet",
            "Adalet Bakanlığı",
            "12 Bilişim Personeli Alım İlanı",
            "Lisans mezunları için KPSS P3 en az 70 puan şartı aranır.",
            "https://pgm.adalet.gov.tr/3",
            "SOZLESMELI_PERSONEL",
        )
        self.assertEqual(1, len(pos_real))
        self.assertEqual(12, pos_real[0]["vacancyCount"])
        self.assertEqual("REQUIREMENTS_VERIFIED", pos_real[0]["extractionStatus"])
        self.assertEqual(["LISANS"], pos_real[0]["requiredEducationLevels"])
        self.assertEqual(["P3"], pos_real[0]["requiredKpssScoreTypes"])
        self.assertEqual(70.0, pos_real[0]["minimumScore"])

    def test_full_orchestrator_lifecycle_persistence_unchanged_failure_and_correction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            schedule = t / "schedule.json"
            state = t / "state.json"
            base = t / "base.json.gz"
            out = t / "latest.json.gz"
            lock = t / "run.lock"
            summary = t / "summary.json"
            self._make_base_snapshot(base, version=3)
            self._make_schedule(schedule, [
                {
                    "id": "adalet",
                    "name": "Adalet",
                    "endpoint": "https://pgm.adalet.gov.tr/",
                    "target_interval_minutes": 30,
                    "stale_after_minutes": 120,
                    "category": "SOZLESMELI_PERSONEL",
                },
                {
                    "id": "yerelyonetimler",
                    "name": "Yerel Yönetimler",
                    "endpoint": "https://yerelyonetimler.csb.gov.tr/",
                    "target_interval_minutes": 30,
                    "stale_after_minutes": 120,
                    "category": "MEMUR_ALIMI",
                },
            ])

            html_v1 = b"<html><body>v1</body></html>"
            html_v2 = b"<html><body>v2</body></html>"
            current_body = {"adalet": html_v1, "fail_yerel": False}
            fetch_counter = {"n": 0}

            def fake_opener(req, timeout=25):
                fetch_counter["n"] += 1
                if "yerelyonetimler" in req.full_url:
                    raise OSError("Connection reset by peer")
                return _FakeHttpResponse(req.full_url, current_body["adalet"], 200, {"ETag": '"v1"' if current_body["adalet"] == html_v1 else '"v2"'})

            ann_state = {"rev": 1, "cancelled": False, "deadline": "2026-12-30"}

            def fake_adapter(source_id: str, **kwargs):
                return {
                    "source_id": source_id,
                    "status": "VERIFIED_PUBLIC_SOURCE",
                    "position_import_capability": "LISTING_AND_PARTIAL_POSITION_EXTRACTION",
                    "announcements": [
                        {
                            "id": "adalet_new_1",
                            "source_id": "adalet",
                            "official_institution": "Adalet Bakanlığı",
                            "title": "10 Bilişim Personeli Alımı" if not ann_state["cancelled"] else "10 Bilişim Personeli Alımı İptal Duyurusu",
                            "category": "SOZLESMELI_PERSONEL",
                            "application_deadline_iso": ann_state["deadline"],
                            "deadline_time_verified": False,
                            "lifecycle_state": "CANCELLED" if ann_state["cancelled"] else "ACTIVE",
                            "official_announcement_url": "https://pgm.adalet.gov.tr/Home/SayfaDetay/1",
                            "is_cancelled": ann_state["cancelled"],
                            "revision_number": ann_state["rev"],
                        }
                    ],
                    "positions": [
                        {
                            "id": "adalet_new_1_p1",
                            "announcementId": "adalet_new_1",
                            "sourceId": "adalet",
                            "positionTitle": "Bilişim Personeli",
                            "vacancyCount": 10 if ann_state["rev"] == 1 else 15,
                            "requiredEducationLevels": ["LISANS"],
                            "requiredKpssScoreTypes": ["P3"],
                            "extractionStatus": "REQUIREMENTS_VERIFIED",
                            "isCancelled": ann_state["cancelled"],
                            "revisionNumber": ann_state["rev"],
                        }
                    ],
                    "filtered_out": {"PROCUREMENT_TENDER": 1},
                }

            # 1. çalıştırma: yeni ilan + yeni pozisyon keşfi; yerelyonetimler başarısız ama eski ÖSYM verisi korunur
            r1 = ms.run_collection_cycle(
                schedule_path=schedule, state_path=state, baseline_snapshot_gz=base, output_snapshot_gz=out,
                lock_path=lock, summary_path=summary, opener=fake_opener, adapter_runner=fake_adapter,
                force=True, polite_delay_s=0.0,
            )
            self.assertGreaterEqual(fetch_counter["n"], 2)
            self.assertTrue(r1["data_changed"])
            self.assertEqual(4, r1["snapshot_version"])
            self.assertEqual(2, r1["announcements_total"])
            self.assertEqual(2, r1["positions_total"])
            self.assertIn("yerelyonetimler", r1["failed_sources"])
            self.assertEqual(1, r1["change_event_summary"]["NEW_ANNOUNCEMENT"])
            self.assertEqual(1, r1["change_event_summary"]["NEW_POSITION"])

            # 2. çalıştırma: değişiklik yok -> sürüm 4 olarak kalmalı
            r2 = ms.run_collection_cycle(
                schedule_path=schedule, state_path=state, baseline_snapshot_gz=base, output_snapshot_gz=out,
                lock_path=lock, summary_path=summary, opener=fake_opener, adapter_runner=fake_adapter,
                force=True, polite_delay_s=0.0,
            )
            self.assertFalse(r2["data_changed"])
            self.assertEqual(4, r2["snapshot_version"])

            # 3. çalıştırma: süre uzatımı + kontenjan değişimi + iptal -> sürüm 5'e çıkmalı
            current_body["adalet"] = html_v2
            ann_state["rev"] = 2
            ann_state["deadline"] = "2027-01-10"
            ann_state["cancelled"] = True
            r3 = ms.run_collection_cycle(
                schedule_path=schedule, state_path=state, baseline_snapshot_gz=base, output_snapshot_gz=out,
                lock_path=lock, summary_path=summary, opener=fake_opener, adapter_runner=fake_adapter,
                force=True, polite_delay_s=0.0,
            )
            self.assertTrue(r3["data_changed"])
            self.assertEqual(5, r3["snapshot_version"])
            self.assertGreaterEqual(r3["change_event_summary"].get("CANCELLED", 0), 1)
            self.assertGreaterEqual(r3["change_event_summary"].get("VACANCY_CHANGE", 0), 1)

            with gzip.open(out, "rt", encoding="utf-8") as f:
                final_snap = json.load(f)
            osym_ann = next(a for a in final_snap["announcements"] if a["id"] == "osym_base_1")
            # Dokunulmayan kaynağın lastVerifiedIso değeri yenilenmemeli
            self.assertEqual("2026-12-21T16:43:05+03:00", osym_ann["lastVerifiedIso"])

    def test_ecdsa_p256_manifest_signing_tamper_rollback_and_repo_binding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            priv, pub = _generate_ephemeral_ec_p256_pair(t)
            base = t / "base.json.gz"
            dist = t / "dist"
            self._make_base_snapshot(base, version=3)

            manifest = ps.build_publication_manifest(
                snapshot_gz=base,
                dist_dir=dist,
                repository="mabilgin16/liyakat-monitor",
                private_key_pem=priv.read_text(encoding="utf-8"),
            )
            manifest_path = dist / "manifest.json"
            self.assertEqual("ECDSA_P256_SIGNED", manifest["signatureStatus"])
            self.assertEqual(3, manifest["snapshotVersion"])
            self.assertTrue(manifest["fullSnapshotUrl"].endswith("/liyakat_snapshot_v3.json.gz"))
            snap_filename = manifest["fullSnapshotUrl"].rsplit("/", 1)[-1]

            # Geçerli imza doğrulaması
            ok, msg = mv.verify_manifest_file(
                manifest_path=manifest_path,
                dist_dir=dist,
                public_key_pem=pub.read_text(encoding="utf-8"),
                require_signature=True,
                min_version=3,
                expected_repo="mabilgin16/liyakat-monitor",
            )
            self.assertTrue(ok, msg)

            # Bozulmuş (tampered) manifest reddedilmeli
            tampered = dict(manifest)
            tampered["snapshotVersion"] = 99
            tampered_path = t / "tampered.json"
            tampered_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
            ok_tamper, _ = mv.verify_manifest_file(
                manifest_path=tampered_path,
                public_key_pem=pub.read_text(encoding="utf-8"),
                require_signature=True,
                expected_repo="mabilgin16/liyakat-monitor",
            )
            self.assertFalse(ok_tamper)

            # Rollback reddedilmeli
            ok_rb, _ = mv.verify_manifest_file(
                manifest_path=manifest_path,
                public_key_pem=pub.read_text(encoding="utf-8"),
                require_signature=True,
                min_version=4,
                expected_repo="mabilgin16/liyakat-monitor",
            )
            self.assertFalse(ok_rb)

            # Yanlış repo reddedilmeli
            ok_repo, _ = mv.verify_manifest_file(
                manifest_path=manifest_path,
                public_key_pem=pub.read_text(encoding="utf-8"),
                require_signature=True,
                expected_repo="attacker/fake-repo",
            )
            self.assertFalse(ok_repo)

            # İçerik değişmeden yeniden yayın aynı sürüm & generatedAtIso üretmeli
            manifest2 = ps.build_publication_manifest(
                snapshot_gz=base,
                dist_dir=dist,
                repository="mabilgin16/liyakat-monitor",
                private_key_pem=priv.read_text(encoding="utf-8"),
            )
            self.assertEqual(manifest["snapshotVersion"], manifest2["snapshotVersion"])
            self.assertEqual(manifest["generatedAtIso"], manifest2["generatedAtIso"])

    def test_workflow_requires_approval_and_uses_minimal_permissions(self) -> None:
        wf_path = ROOT.parent / ".github" / "workflows" / "liyakat-monitor.yml"
        if not wf_path.exists():
            self.skipTest("Workflow file not present in this layout")
        wf = wf_path.read_text(encoding="utf-8")
        self.assertIn("\n  schedule:\n", wf)
        self.assertIn("cron: '*/30 * * * *'", wf)
        self.assertIn("vars.LIYAKAT_AUTO_PUBLISH_ENABLED == 'true'", wf)
        self.assertIn("--require-signature", wf)
        self.assertIn("--require-signing-key", wf)
        self.assertIn("LIYAKAT_AUTO_PUBLISH_ENABLED", wf)
        self.assertIn("contents: write", wf)
        self.assertIn("--mode collect", wf)
        self.assertNotIn("monitor_dry_run_ok", wf)


if __name__ == "__main__":
    unittest.main()
