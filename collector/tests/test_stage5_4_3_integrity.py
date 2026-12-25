"""
Stage 5.4.3 Final Referential Integrity Hotfix regression tests.

Covers:
  a) Quarantined parent with dependent follow-up (including Run #5 IDs
     saglik_9b50b5ae29cab5132d822796 -> saglik_df217ed6a1bb0fa8e6202caf):
     - exclusive non-recruitment dependent -> quarantined (never mis-linked!)
     - independent external recruitment evidence -> preserved in REVIEW_UNLINKED_FOLLOW_UP
  b) Missing parent -> REVIEW_UNLINKED_FOLLOW_UP with cleared active refs & retained audit ref
  c) Aliased parent (multi-hop chain) -> remapped to canonical retained ID
  d) Multiple dependent events (incl. chained grandchild) -> fixed-point resolution
  e) Ambiguous follow-up & REVIEW_EVENT_IDENTITY_CONFLICT preservation (duyuru-1 vs duyuru-3)
  f) Circular parent relationships, alias cycles, dangling aliases, orphan positions
  g) Repeated reconciliation idempotence (second pass 0 before / 0 after)
  h) Production collector path (monitor_service.py) with apply_reconciliation=True & False
     plus stale cache resurrection blocking via tombstones
  i) End-to-end verify_artifact_stage543 -> 24/24 checks pass & artifact unchanged
"""

from __future__ import annotations

import gzip
import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

COLLECTOR_ROOT = Path(__file__).resolve().parent.parent
if str(COLLECTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(COLLECTOR_ROOT))

from collector.dedup_and_validation import enforce_referential_integrity
from monitor_service import run_collection_cycle
from reconcile_stage5_4_1 import reconcile_snapshot_data, sanitize_monitor_state
from verify_artifact_stage5_4_3 import verify_artifact_stage543

NOW_ISO = "2026-12-25T10:00:00+03:00"


def _mock_opener(req, timeout=20):
    class _Resp:
        status = 200
        headers = {}

        def read(self):
            return b"<html><body>ok</body></html>"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    return _Resp()


def _dhy_132_parent() -> dict:
    return {
        "id": "saglik_9b50b5ae29cab5132d822796",
        "campaignId": "saglik_9b50b5ae29cab5132d822796",
        "sourceId": "saglik",
        "institutionId": "saglik",
        "officialInstitution": "T.C. Sağlık Bakanlığı",
        "title": "132. Dönem Devlet Hizmeti Yükümlülüğü Kurası İlanı",
        "announcementEvent": "ORIGINAL_RECRUITMENT",
        "officialAnnouncementUrl": "https://yhgm.saglik.gov.tr/TR,99001/132-dhy-kurasi.html",
        "publicationDate": "2026-12-01",
    }


def _dhy_132_followup(*, title: str | None = None, summary: str = "") -> dict:
    return {
        "id": "saglik_df217ed6a1bb0fa8e6202caf",
        "campaignId": "saglik_9b50b5ae29cab5132d822796",
        "parentAnnouncementId": "saglik_9b50b5ae29cab5132d822796",
        "linkedRecruitmentId": "saglik_9b50b5ae29cab5132d822796",
        "sourceId": "saglik",
        "institutionId": "saglik",
        "officialInstitution": "T.C. Sağlık Bakanlığı",
        "title": title or "Kura Tarihi ve Yer Bilgilendirmesi",
        "summary": summary,
        "announcementEvent": "LOTTERY_ANNOUNCEMENT",
        "officialAnnouncementUrl": "https://yhgm.saglik.gov.tr/TR,99002/kura-tarihi.html",
        "publicationDate": "2026-12-10",
    }


class TestStage543ReferentialIntegrity(unittest.TestCase):
    def test_01_quarantined_dhy_parent_exclusive_dependent_quarantined(self) -> None:
        snap = {
            "snapshotVersion": 8,
            "announcements": [_dhy_132_parent(), _dhy_132_followup()],
            "positions": [
                {
                    "id": "pos_dhy_followup",
                    "announcementId": "saglik_df217ed6a1bb0fa8e6202caf",
                    "title": "Hekim",
                    "vacancyCount": 1,
                }
            ],
        }
        reconciled, report = reconcile_snapshot_data(
            snap, now_iso=NOW_ISO, include_verified_campaigns=True
        )
        ann_ids = {a["id"] for a in reconciled["announcements"]}
        self.assertNotIn("saglik_9b50b5ae29cab5132d822796", ann_ids)
        self.assertNotIn("saglik_df217ed6a1bb0fa8e6202caf", ann_ids)
        self.assertIn("saglik_2026_8939_surekli_isci", ann_ids)

        removed_map = {r["id"]: r for r in report["removedInvalidRecords"]}
        self.assertEqual("INTERNAL_PERSONNEL_TRANSFER", removed_map["saglik_9b50b5ae29cab5132d822796"]["reason"])
        self.assertEqual("DEPENDENT_ON_QUARANTINED_PARENT", removed_map["saglik_df217ed6a1bb0fa8e6202caf"]["reason"])
        self.assertEqual(
            "saglik_9b50b5ae29cab5132d822796",
            removed_map["saglik_df217ed6a1bb0fa8e6202caf"]["originalParentAnnouncementId"],
        )

        # Orphan position under quarantined follow-up must also be dropped
        pos_ids = {p["id"] for p in reconciled["positions"]}
        self.assertNotIn("pos_dhy_followup", pos_ids)

        self.assertGreaterEqual(report["orphanReferencesBefore"], 1)
        self.assertEqual(0, report["orphanReferencesAfter"])
        self.assertEqual(0, report["referentialIntegrityAudit"]["orphanReferencesAfter"])

        # Sanitize monitor state blocks stale resurrection of BOTH parent and dependent
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "monitor_state.json"
            sp.write_text(
                json.dumps(
                    {
                        "seen_announcements": {
                            "saglik_9b50b5ae29cab5132d822796": {"id": "saglik_9b50b5ae29cab5132d822796"},
                            "saglik_df217ed6a1bb0fa8e6202caf": {"id": "saglik_df217ed6a1bb0fa8e6202caf"},
                        },
                        "campaign_id_aliases": {
                            "old_dhy_alias": "saglik_df217ed6a1bb0fa8e6202caf",
                        },
                    }
                ),
                encoding="utf-8",
            )
            removed_ids = {r["id"] for r in report["removedInvalidRecords"]}
            sanitize_monitor_state(sp, removed_ids, alias_map=report["campaignIdAliases"])
            st = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual({}, st["seen_announcements"])
            self.assertIn("saglik_df217ed6a1bb0fa8e6202caf", st["excluded_invalid_ids"])
            self.assertNotIn("old_dhy_alias", st["campaign_id_aliases"])

    def test_02_quarantined_parent_with_independent_evidence_preserved_unlinked(self) -> None:
        independent_followup = _dhy_132_followup(
            title="100 Sürekli İşçi Alımı Kura Tarihi Hakkında Duyuru",
            summary="Açıktan atama ilanı kapsamında ayrı dış alım kura duyurusu.",
        )
        snap = {
            "snapshotVersion": 8,
            "announcements": [_dhy_132_parent(), independent_followup],
            "positions": [],
        }
        reconciled, report = reconcile_snapshot_data(
            snap, now_iso=NOW_ISO, include_verified_campaigns=False
        )
        by_id = {a["id"]: a for a in reconciled["announcements"]}
        self.assertNotIn("saglik_9b50b5ae29cab5132d822796", by_id)
        self.assertIn("saglik_df217ed6a1bb0fa8e6202caf", by_id)
        kept = by_id["saglik_df217ed6a1bb0fa8e6202caf"]
        self.assertIsNone(kept.get("parentAnnouncementId"))
        self.assertIsNone(kept.get("linkedRecruitmentId"))
        self.assertEqual("saglik_9b50b5ae29cab5132d822796", kept.get("originalParentAnnouncementId"))
        self.assertEqual("PARENT_QUARANTINED_UNLINKED", kept.get("parentReferenceStatus"))
        self.assertEqual("REVIEW_UNLINKED_FOLLOW_UP", kept.get("triageDisposition"))
        self.assertEqual(0, report["orphanReferencesAfter"])
        unlinked_q = {x["id"]: x for x in report["reviewQueue"]["unlinkedFollowUp"]}
        self.assertIn("saglik_df217ed6a1bb0fa8e6202caf", unlinked_q)
        self.assertEqual(
            "saglik_9b50b5ae29cab5132d822796",
            unlinked_q["saglik_df217ed6a1bb0fa8e6202caf"]["originalParentAnnouncementId"],
        )

    def test_03_missing_parent_queued_unlinked_and_audited(self) -> None:
        orphan = {
            "id": "yok_orphan_exam_1",
            "campaignId": "nonexistent_parent_999",
            "parentAnnouncementId": "nonexistent_parent_999",
            "linkedRecruitmentId": "nonexistent_parent_999",
            "sourceId": "yok",
            "institutionId": "yok",
            "officialInstitution": "YÖK",
            "title": "Sözlü Sınav Takvimi Duyurusu",
            "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
            "officialAnnouncementUrl": "https://www.yok.gov.tr/duyuru/sinav-takvimi",
            "publicationDate": "2026-12-12",
        }
        snap = {"snapshotVersion": 8, "announcements": [orphan], "positions": []}
        reconciled, report = reconcile_snapshot_data(
            snap, now_iso=NOW_ISO, include_verified_campaigns=False
        )
        kept = reconciled["announcements"][0]
        self.assertIsNone(kept.get("parentAnnouncementId"))
        self.assertIsNone(kept.get("linkedRecruitmentId"))
        self.assertEqual("yok_orphan_exam_1", kept.get("campaignId"))
        self.assertEqual("nonexistent_parent_999", kept.get("originalParentAnnouncementId"))
        self.assertEqual("PARENT_NOT_FOUND", kept.get("parentReferenceStatus"))
        self.assertEqual("REVIEW_UNLINKED_FOLLOW_UP", kept.get("triageDisposition"))
        self.assertEqual(0, report["orphanReferencesAfter"])
        self.assertEqual(1, len(report["reviewQueue"]["unlinkedFollowUp"]))

    def test_04_aliased_parent_multi_hop_resolution(self) -> None:
        canon_parent = {
            "id": "osym_kpss_2026_2",
            "campaignId": "osym_kpss_2026_2",
            "sourceId": "osym",
            "institutionId": "osym",
            "officialInstitution": "ÖSYM",
            "title": "KPSS-2026/2 Merkezi Yerleştirme Tercih Kılavuzu",
            "announcementEvent": "ORIGINAL_RECRUITMENT",
            "officialAnnouncementUrl": "https://www.osym.gov.tr/TR,29999/kpss-2026-2.html",
            "publicationDate": "2026-12-17",
            "totalQuota": 1822,
        }
        child = {
            "id": "osym_followup_1",
            "campaignId": "osym_alias_hop_1",
            "parentAnnouncementId": "osym_alias_hop_1",
            "linkedRecruitmentId": "osym_alias_hop_1",
            "sourceId": "osym",
            "institutionId": "osym",
            "officialInstitution": "ÖSYM",
            "title": "KPSS-2026/2 Başvuru Süresinin Uzatılması",
            "announcementEvent": "DEADLINE_EXTENSION",
            "officialAnnouncementUrl": "https://www.osym.gov.tr/TR,30001/kpss-2026-2-uzatma.html",
            "publicationDate": "2026-12-20",
        }
        aliases = {
            "osym_alias_hop_1": "osym_alias_hop_2",
            "osym_alias_hop_2": "osym_kpss_2026_2",
            "dangling_alias": "deleted_target_xyz",
        }
        retained, _, clean_aliases, audit = enforce_referential_integrity(
            [canon_parent, child],
            [],
            removed_records=[],
            alias_map=aliases,
        )
        by_id = {a["id"]: a for a in retained}
        resolved_child = by_id["osym_followup_1"]
        self.assertEqual("osym_kpss_2026_2", resolved_child["parentAnnouncementId"])
        self.assertEqual("osym_kpss_2026_2", resolved_child["linkedRecruitmentId"])
        self.assertEqual("osym_kpss_2026_2", resolved_child["campaignId"])
        self.assertEqual("osym_alias_hop_1", resolved_child["aliasedFromParentId"])
        self.assertNotIn("dangling_alias", clean_aliases)
        self.assertEqual("osym_kpss_2026_2", clean_aliases["osym_alias_hop_1"])
        self.assertEqual(0, audit["orphanReferencesAfter"])
        self.assertGreaterEqual(audit["aliasedParentReferencesResolvedCount"], 1)
        self.assertGreaterEqual(audit["danglingAliasesRemovedCount"], 1)

    def test_05_multiple_dependents_including_chained_grandchild(self) -> None:
        dep_1 = {
            "id": "saglik_dep_1",
            "parentAnnouncementId": "saglik_9b50b5ae29cab5132d822796",
            "sourceId": "saglik",
            "institutionId": "saglik",
            "officialInstitution": "T.C. Sağlık Bakanlığı",
            "title": "Kura Listesi Duyurusu",
            "announcementEvent": "LOTTERY_ANNOUNCEMENT",
            "officialAnnouncementUrl": "https://yhgm.saglik.gov.tr/dep-1",
        }
        dep_2 = {
            "id": "saglik_dep_2",
            "parentAnnouncementId": "saglik_9b50b5ae29cab5132d822796",
            "sourceId": "saglik",
            "institutionId": "saglik",
            "officialInstitution": "T.C. Sağlık Bakanlığı",
            "title": "Belge Teslim Takvimi",
            "announcementEvent": "DOCUMENT_SUBMISSION",
            "officialAnnouncementUrl": "https://yhgm.saglik.gov.tr/dep-2",
        }
        grandchild = {
            "id": "saglik_dep_grandchild",
            "parentAnnouncementId": "saglik_dep_1",
            "sourceId": "saglik",
            "institutionId": "saglik",
            "officialInstitution": "T.C. Sağlık Bakanlığı",
            "title": "Kura Sonucu Hakkında Duyuru",
            "announcementEvent": "LOTTERY_RESULT",
            "officialAnnouncementUrl": "https://yhgm.saglik.gov.tr/dep-grandchild",
        }
        snap = {
            "snapshotVersion": 8,
            "announcements": [_dhy_132_parent(), dep_1, dep_2, grandchild],
            "positions": [],
        }
        reconciled, report = reconcile_snapshot_data(
            snap, now_iso=NOW_ISO, include_verified_campaigns=False
        )
        self.assertEqual(0, len(reconciled["announcements"]))
        removed_ids = {r["id"] for r in report["removedInvalidRecords"]}
        self.assertEqual(
            {
                "saglik_9b50b5ae29cab5132d822796",
                "saglik_dep_1",
                "saglik_dep_2",
                "saglik_dep_grandchild",
            },
            removed_ids,
        )
        self.assertEqual(0, report["orphanReferencesAfter"])
        self.assertEqual(3, report["referentialIntegrityAudit"]["quarantinedDependentEventsCount"])

    def test_06_identity_conflict_preserved_alongside_ambiguous_followup(self) -> None:
        iskur_1 = {
            "id": "iskur_324ad6c1a781f48d09377828",
            "sourceId": "iskur",
            "institutionId": "iskur",
            "officialInstitution": "İŞKUR",
            "title": "Sözleşmeli Bilişim Personeli Sözlü/Uygulamalı Sınava Girmeye Hak Kazananlar Hakkında Duyuru",
            "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
            "officialAnnouncementUrl": "https://www.iskur.gov.tr/duyurular/duyuru-1/",
            "publicationDate": "2026-12-10",
        }
        iskur_3 = {
            "id": "iskur_db6a521815134c57d67d8294",
            "sourceId": "iskur",
            "institutionId": "iskur",
            "officialInstitution": "İŞKUR",
            "title": "Sözleşmeli Bilişim Personeli Sözlü/Uygulamalı Sınava Girmeye Hak Kazananlar Hakkında Duyuru",
            "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
            "officialAnnouncementUrl": "https://www.iskur.gov.tr/duyurular/duyuru-3/",
            "publicationDate": "2026-12-10",
        }
        # Point one conflict record to the quarantined DHY parent -> must NOT be quarantined or merged!
        iskur_1["parentAnnouncementId"] = "saglik_9b50b5ae29cab5132d822796"
        iskur_1["eventIdentityStatus"] = "IDENTITY_CONFLICT_REVIEW_REQUIRED"
        iskur_1["triageDisposition"] = "REVIEW_EVENT_IDENTITY_CONFLICT"
        iskur_1["identityConflictPartnerIds"] = ["iskur_db6a521815134c57d67d8294"]

        ambiguous_fu = {
            "id": "adalet_ambig_ext",
            "sourceId": "adalet",
            "institutionId": "adalet",
            "officialInstitution": "T.C. Adalet Bakanlığı",
            "title": "Sözleşmeli Personel Alımı Başvuru Süresinin Uzatılmasına Dair Duyuru",
            "announcementEvent": "DEADLINE_EXTENSION",
            "officialAnnouncementUrl": "https://pgm.adalet.gov.tr/duyuru/uzatma",
        }
        snap = {
            "snapshotVersion": 8,
            "announcements": [_dhy_132_parent(), iskur_1, iskur_3, ambiguous_fu],
            "positions": [],
        }
        reconciled, report = reconcile_snapshot_data(
            snap, now_iso=NOW_ISO, include_verified_campaigns=False
        )
        by_id = {a["id"]: a for a in reconciled["announcements"]}
        self.assertIn("iskur_324ad6c1a781f48d09377828", by_id)
        self.assertIn("iskur_db6a521815134c57d67d8294", by_id)
        self.assertEqual(
            "IDENTITY_CONFLICT_REVIEW_REQUIRED",
            by_id["iskur_324ad6c1a781f48d09377828"]["eventIdentityStatus"],
        )
        self.assertEqual(
            ["iskur_db6a521815134c57d67d8294"],
            by_id["iskur_324ad6c1a781f48d09377828"]["identityConflictPartnerIds"],
        )
        self.assertIsNone(by_id["iskur_324ad6c1a781f48d09377828"].get("parentAnnouncementId"))
        self.assertEqual(2, len(report["reviewQueue"]["identityConflicts"]))
        self.assertEqual(
            "REVIEW_UNLINKED_FOLLOW_UP",
            by_id["adalet_ambig_ext"]["triageDisposition"],
        )
        self.assertEqual(0, report["orphanReferencesAfter"])

    def test_07_circular_parent_and_alias_cycles_broken(self) -> None:
        a = {
            "id": "node_a",
            "parentAnnouncementId": "node_b",
            "announcementEvent": "AMENDMENT",
            "title": "Düzeltme A",
        }
        b = {
            "id": "node_b",
            "parentAnnouncementId": "node_a",
            "announcementEvent": "AMENDMENT",
            "title": "Düzeltme B",
        }
        self_ref = {
            "id": "node_self",
            "parentAnnouncementId": "node_self",
            "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
            "title": "Öz Referanslı Duyuru",
        }
        alias_cyc_node = {
            "id": "node_alias_cyc",
            "parentAnnouncementId": "cyc_1",
            "announcementEvent": "DOCUMENT_SUBMISSION",
            "title": "Alias Döngülü Duyuru",
        }
        retained, clean_pos, clean_aliases, audit = enforce_referential_integrity(
            [a, b, self_ref, alias_cyc_node],
            [{"id": "orphan_pos", "announcementId": "ghost_ann"}],
            alias_map={"cyc_1": "cyc_2", "cyc_2": "cyc_1"},
        )
        by_id = {x["id"]: x for x in retained}
        for nid in ("node_a", "node_b", "node_self", "node_alias_cyc"):
            self.assertIsNone(by_id[nid].get("parentAnnouncementId"))
            self.assertEqual("REVIEW_UNLINKED_FOLLOW_UP", by_id[nid].get("triageDisposition"))
        self.assertEqual("CYCLE_BROKEN", by_id["node_self"]["parentReferenceStatus"])
        self.assertEqual("ALIAS_CYCLE_BROKEN", by_id["node_alias_cyc"]["parentReferenceStatus"])
        self.assertEqual([], clean_pos)
        self.assertEqual({}, clean_aliases)
        self.assertEqual(0, audit["orphanReferencesAfter"])
        self.assertGreaterEqual(audit["circularReferencesBrokenCount"], 3)
        self.assertEqual(1, audit["droppedOrphanPositionsCount"])

    def test_08_repeated_reconciliation_is_idempotent(self) -> None:
        snap = {
            "snapshotVersion": 8,
            "announcements": [
                _dhy_132_parent(),
                _dhy_132_followup(),
                {
                    "id": "yok_orphan_exam_idem",
                    "parentAnnouncementId": "missing_parent_idem",
                    "sourceId": "yok",
                    "institutionId": "yok",
                    "officialInstitution": "YÖK",
                    "title": "Sözlü Sınav Yeri Duyurusu",
                    "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                    "officialAnnouncementUrl": "https://www.yok.gov.tr/duyuru/sinav-yeri",
                    "publicationDate": "2026-12-11",
                },
            ],
            "positions": [],
        }
        rec1, rep1 = reconcile_snapshot_data(snap, now_iso=NOW_ISO, include_verified_campaigns=True)
        self.assertGreaterEqual(rep1["orphanReferencesBefore"], 2)
        self.assertEqual(0, rep1["orphanReferencesAfter"])

        rec2, rep2 = reconcile_snapshot_data(rec1, now_iso=NOW_ISO, include_verified_campaigns=True)
        self.assertEqual(0, rep2["orphanReferencesBefore"])
        self.assertEqual(0, rep2["orphanReferencesAfter"])

        h1 = hashlib.sha256(json.dumps(rec1["announcements"], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        h2 = hashlib.sha256(json.dumps(rec2["announcements"], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(h1, h2)
        p1 = hashlib.sha256(json.dumps(rec1["positions"], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        p2 = hashlib.sha256(json.dumps(rec2["positions"], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(p1, p2)
        q1 = hashlib.sha256(json.dumps(rep1["reviewQueue"], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        q2 = hashlib.sha256(json.dumps(rep2["reviewQueue"], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        self.assertEqual(q1, q2)

    def test_09_monitor_service_both_modes_enforce_integrity_and_block_resurrection(self) -> None:
        for apply_rec in (True, False):
            with self.subTest(apply_reconciliation=apply_rec), tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                sched_path = tmp / "schedule.json"
                sched_path.write_text(
                    json.dumps(
                        {
                            "timezone": "Europe/Istanbul",
                            "free_tier_budget_guards": {"request_timeout_seconds": 10},
                            "sources": [
                                {
                                    "id": "saglik",
                                    "endpoint": "https://yhgm.saglik.gov.tr/",
                                    "check_interval_minutes": 1,
                                    "enabled": True,
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                base_gz = tmp / "base.json.gz"
                out_gz = tmp / "out.json.gz"
                state_p = tmp / "monitor_state.json"
                lock_p = tmp / ".lock"
                sum_p = tmp / "summary.json"

                valid_parent = {
                    "id": "adalet_2026_18_muhendis",
                    "campaignId": "adalet_2026_18_muhendis",
                    "sourceId": "adalet",
                    "institutionId": "adalet",
                    "officialInstitution": "T.C. Adalet Bakanlığı",
                    "title": "2026 Yılı Sözleşmeli Mühendis Alımı İlanı (18 Pozisyon)",
                    "announcementEvent": "ORIGINAL_RECRUITMENT",
                    "announcementType": "CONTRACTED_PERSONNEL",
                    "lifecycleState": "ACTIVE",
                    "campaignState": "APPLICATION_OPEN",
                    "officialAnnouncementUrl": "https://pgm.adalet.gov.tr/Home/SayfaDetay/2026-muhendis",
                    "applicationStartDateIso": "2026-12-15T00:00:00+03:00",
                    "applicationDeadlineIso": "2026-12-29T23:59:59+03:00",
                    "deadlineTimeVerified": True,
                    "applicationInstructions": "Başvurular Kariyer Kapısı üzerinden yapılır.",
                    "totalQuota": 18,
                    "verificationStatus": "OFFICIAL_PDF_VERIFIED",
                    "lastVerifiedIso": NOW_ISO,
                    "officialEvidence": {
                        "officialAnnouncementUrl": "https://pgm.adalet.gov.tr/Home/SayfaDetay/2026-muhendis",
                        "verificationTimestampIso": NOW_ISO,
                        "quotaEvidence": {"totalQuota": 18},
                    },
                }
                base_snap = {
                    "snapshotVersion": 8,
                    "announcements": [valid_parent, _dhy_132_parent(), _dhy_132_followup()],
                    "positions": [
                        {
                            "id": "pos_adalet_eng_1",
                            "announcementId": "adalet_2026_18_muhendis",
                            "campaignId": "adalet_2026_18_muhendis",
                            "institution": "T.C. Adalet Bakanlığı",
                            "title": "Mühendis",
                            "vacancyCount": 18,
                            "isPermanentPublicEmployment": True,
                        }
                    ],
                    "campaignIdAliases": {"stale_alias": "saglik_df217ed6a1bb0fa8e6202caf"},
                }
                with gzip.open(base_gz, "wt", encoding="utf-8") as gz:
                    json.dump(base_snap, gz, ensure_ascii=False)
                state_p.write_text(
                    json.dumps({"campaign_id_aliases": {"stale_alias": "saglik_df217ed6a1bb0fa8e6202caf"}}),
                    encoding="utf-8",
                )

                with patch("monitor_service.urllib.request.urlopen", side_effect=_mock_opener):
                    summary = run_collection_cycle(
                        schedule_path=sched_path,
                        state_path=state_p,
                        baseline_snapshot_gz=base_gz,
                        output_snapshot_gz=out_gz,
                        lock_path=lock_p,
                        summary_path=sum_p,
                        adapter_runner=lambda *a, **k: {
                            "accessibility_status": "VERIFIED_PUBLIC_SOURCE",
                            "position_import_capability": "LISTING_DISCOVERY_ONLY",
                            "announcements": [
                                {
                                    "id": "saglik_9b50b5ae29cab5132d822796",
                                    "source_id": "saglik",
                                    "official_institution": "T.C. Sağlık Bakanlığı",
                                    "title": "132. Dönem Devlet Hizmeti Yükümlülüğü Kurası İlanı",
                                    "official_announcement_url": "https://yhgm.saglik.gov.tr/TR,99001/132-dhy-kurasi.html",
                                },
                                {
                                    "id": "saglik_df217ed6a1bb0fa8e6202caf",
                                    "source_id": "saglik",
                                    "official_institution": "T.C. Sağlık Bakanlığı",
                                    "title": "Kura Tarihi ve Yer Bilgilendirmesi",
                                    "parent_announcement_id": "saglik_9b50b5ae29cab5132d822796",
                                    "official_announcement_url": "https://yhgm.saglik.gov.tr/TR,99002/kura-tarihi.html",
                                },
                            ],
                            "positions": [],
                        },
                        force=True,
                        polite_delay_s=0.0,
                        apply_reconciliation=apply_rec,
                        reconcile_include_verified=False,
                    )

                rec_sum = summary["reconciliation_summary"]
                self.assertEqual(0, rec_sum["orphanReferencesAfter"])
                saved_state = json.loads(state_p.read_text(encoding="utf-8"))
                self.assertIn("saglik_9b50b5ae29cab5132d822796", saved_state["excluded_invalid_ids"])
                self.assertIn("saglik_df217ed6a1bb0fa8e6202caf", saved_state["excluded_invalid_ids"])
                self.assertNotIn("stale_alias", saved_state.get("campaign_id_aliases", {}))
                if not apply_rec:
                    self.assertTrue(rec_sum["referentialIntegrityApplied"])

    def test_10_synthetic_run5_v8_passes_all_24_verifier_checks(self) -> None:
        base_snap_path = COLLECTOR_ROOT / "data" / "liyakat_snapshot_v4_reconciled.json.gz"
        if not base_snap_path.exists():
            self.skipTest("baseline reconciled snapshot not present")
        with gzip.open(base_snap_path, "rt", encoding="utf-8") as gz:
            snap = json.load(gz)
        snap["snapshotVersion"] = 8
        snap["announcements"] = list(snap.get("announcements") or []) + [
            _dhy_132_parent(),
            _dhy_132_followup(),
            {
                "id": "iskur_324ad6c1a781f48d09377828",
                "sourceId": "iskur",
                "institutionId": "iskur",
                "officialInstitution": "İŞKUR",
                "title": "Sözleşmeli Bilişim Personeli Sözlü/Uygulamalı Sınava Girmeye Hak Kazananlar Hakkında Duyuru",
                "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                "officialAnnouncementUrl": "https://www.iskur.gov.tr/duyurular/duyuru-1/",
                "publicationDate": "2026-12-10",
            },
            {
                "id": "iskur_db6a521815134c57d67d8294",
                "sourceId": "iskur",
                "institutionId": "iskur",
                "officialInstitution": "İŞKUR",
                "title": "Sözleşmeli Bilişim Personeli Sözlü/Uygulamalı Sınava Girmeye Hak Kazananlar Hakkında Duyuru",
                "announcementEvent": "EXAMINATION_ANNOUNCEMENT",
                "officialAnnouncementUrl": "https://www.iskur.gov.tr/duyurular/duyuru-3/",
                "publicationDate": "2026-12-10",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            snap_gz = Path(td) / "liyakat_snapshot_v8.json.gz"
            with gzip.open(snap_gz, "wt", encoding="utf-8") as gz:
                json.dump(snap, gz, ensure_ascii=False)
            art_zip = Path(td) / "synthetic_run5_v8.zip"
            with zipfile.ZipFile(art_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(snap_gz, arcname="liyakat_snapshot_v8.json.gz")
            sha_before = hashlib.sha256(art_zip.read_bytes()).hexdigest()
            rc, rep = verify_artifact_stage543(art_zip, now_iso=NOW_ISO)
            sha_after = hashlib.sha256(art_zip.read_bytes()).hexdigest()
            self.assertEqual(sha_before, sha_after)
            failed = [c["name"] for c in rep["checks"] if not c["passed"]]
            self.assertEqual(0, rc, failed)
            self.assertTrue(rep["overallPassed"])
            self.assertEqual(24, rep["checksTotal"])
            self.assertEqual(24, rep["checksPassed"])


if __name__ == "__main__":
    unittest.main()
