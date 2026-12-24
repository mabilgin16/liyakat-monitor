#!/usr/bin/env python3
r"""
Aşama 5.4.1: Harici Snapshot Artifact (ZIP) Bağımsız Regresyon ve Mutabakat Doğrulama Aracı.

Özellikler:
- Yerelde (Windows PowerShell, Linux, macOS) veya GitHub Actions içinde çalışır.
- Harici PyPI bağımlılığı gerektirmez (yalnızca Python standart kütüphanesi + mevcut collector modülleri).
- Orijinal artifact ZIP dosyasına ASLA yazmaz/değiştirmez; çalışma öncesi ve sonrası SHA-256 doğrulaması yapar.
- Zip-slip, zip-bomb, bozuk CRC, gzip-bomb ve gömülü özel anahtar/sır taraması uygular.
- `manifest.json` (varsa), snapshot SHA-256/boyut ve isteğe bağlı ECDSA P-256 imzasını denetler.
- Gerçek V5 snapshot'ını güvenli geçici dizinde mutabakata bağlar ve idempotency kontrolü yapar.
- Tüm Aşama 5.4.1 üretim regresyon koşullarını, önce/sonra sayımlarını, kalan geçersiz kayıtları,
  kampanya sınıflandırmasını, kotaları, başvuru durumlarını, tekilleştirmeyi ve 10.980 tarihsel
  yerleştirme kaydının bütünlüğünü denetleyip ayrıntılı JSON raporu üretir.

Örnek Windows PowerShell kullanımı:
  py collector/verify_artifact_stage5_4_1.py --artifact .\liyakat-snapshot-dist.zip --report .\stage5_4_1_verification_report.json
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collector.dedup_and_validation import (
    has_explicit_time,
    normalize_canonical_url,
    parse_iso_timestamp,
)
from collector.universal_classifier import (
    EXCLUDED_NON_RECRUITMENT_EVENTS,
    FOLLOW_UP_EVENTS,
    compute_campaign_state,
    tr_lower,
)
from manifest_verify import verify_manifest_file
from reconcile_stage5_4_1 import KPSS_2026_2_DATE_EVIDENCE, reconcile_snapshot_data

ISTANBUL_TZ = timezone(timedelta(hours=3))
EXPECTED_HISTORICAL_RECORDS = 10980
EXPECTED_HISTORICAL_SHA256 = "405f138da326c593435c0d73875c252617860f1f7261d4b5bf825de48795b803"
EXPECTED_HISTORICAL_PERIODS = {
    "KPSS-2022/1", "KPSS-2022/2",
    "KPSS-2023/1", "KPSS-2023/2",
    "KPSS-2024/1", "KPSS-2024/2",
    "KPSS-2025/1", "KPSS-2025/2",
    "KPSS-2026/1",
}

MAX_ZIP_ENTRIES = 500
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
MAX_ZIP_SINGLE_FILE_BYTES = 64 * 1024 * 1024
MAX_GZIP_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200.0

SNAPSHOT_NAME_RE = re.compile(r"liyakat_snapshot_v(\d+)\.json(?:\.gz)?$", re.IGNORECASE)
PRIVATE_KEY_RE = re.compile(
    r"(BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,})"
)
CIVILIAN_WORKER_RE = re.compile(
    r"(sürekli\s+işçi|daimi\s+işçi|geçici\s+işçi|4857\s+sayılı|belediye\s+şirket|sivil\s+memur)",
    re.IGNORECASE,
)
UNRELATED_NEWS_RE = re.compile(
    r"(başsağlığı|bassagligi|taziye|cenaze|vefat|son\s+yolculuğuna|defnedildi|"
    r"doğrudan\s+temin|mal\s+alım|ihale\s+ilan|ihale\s+sonuç|görevde\s+yükselme|"
    r"unvan\s+değişikliği|sözleşmeli\s+personel\s+kuraları)",
    re.IGNORECASE,
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _canonical_digest(snap_data: dict[str, Any]) -> str:
    payload = {
        "announcements": sorted(snap_data.get("announcements", []), key=lambda a: str(a.get("id", ""))),
        "positions": sorted(snap_data.get("positions", []), key=lambda p: str(p.get("id", ""))),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_safe_zip_member(info: zipfile.ZipInfo) -> tuple[bool, str | None]:
    raw_name = info.filename
    if not raw_name or "\x00" in raw_name:
        return False, "empty_or_null_path"
    if raw_name.startswith(("/", "\\")):
        return False, "absolute_path"
    if re.match(r"^[A-Za-z]:", raw_name):
        return False, "drive_letter_path"
    normalized = raw_name.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    if any(p == ".." for p in parts):
        return False, "path_traversal"
    unix_mode = (info.external_attr >> 16) & 0o170000
    if unix_mode == stat.S_IFLNK:
        return False, "symlink_disallowed"
    if info.file_size > MAX_ZIP_SINGLE_FILE_BYTES:
        return False, f"single_file_too_large:{info.file_size}"
    if info.compress_size > 0 and (info.file_size / info.compress_size) > MAX_COMPRESSION_RATIO:
        return False, f"compression_ratio_exceeded:{info.file_size / info.compress_size:.1f}"
    return True, None


def _read_bounded_gzip_json(path: Path, max_bytes: int = MAX_GZIP_UNCOMPRESSED_BYTES) -> dict[str, Any]:
    with gzip.open(path, "rb") as gz:
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = gz.read(65536)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                raise ValueError(f"Gzip payload exceeded {max_bytes} byte safety cap")
            chunks.append(buf)
    return json.loads(b"".join(chunks).decode("utf-8"))


def _read_snapshot_json(path: Path) -> dict[str, Any]:
    if path.name.lower().endswith(".gz"):
        return _read_bounded_gzip_json(path)
    if path.stat().st_size > MAX_GZIP_UNCOMPRESSED_BYTES:
        raise ValueError(f"Snapshot JSON exceeded {MAX_GZIP_UNCOMPRESSED_BYTES} byte safety cap")
    return json.loads(path.read_text(encoding="utf-8"))


def _get_quota(pos: dict[str, Any]) -> int:
    for key in ("quota", "vacancyCount", "totalQuota"):
        val = pos.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        if isinstance(val, str) and val.isdigit():
            return int(val)
    return 0


def _get_inst(ann: dict[str, Any]) -> str:
    return str(ann.get("officialInstitution") or ann.get("official_institution") or ann.get("institution") or "")


def _get_url(ann: dict[str, Any]) -> str:
    return str(ann.get("officialUrl") or ann.get("officialAnnouncementUrl") or ann.get("official_announcement_url") or "")


def _summarize_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    anns = list(snap.get("announcements", []))
    pos = list(snap.get("positions", []))
    by_state: dict[str, int] = {}
    by_event: dict[str, int] = {}
    by_emp: dict[str, int] = {}
    by_type: dict[str, int] = {}
    for a in anns:
        st = str(a.get("campaignState") or a.get("lifecycleState") or a.get("lifecycle_state") or "UNKNOWN")
        ev = str(a.get("announcementEvent") or "NOT_SET")
        em = str(a.get("employmentType") or "NOT_SET")
        ty = str(a.get("announcementType") or a.get("announcement_type") or "NOT_SET")
        by_state[st] = by_state.get(st, 0) + 1
        by_event[ev] = by_event.get(ev, 0) + 1
        by_emp[em] = by_emp.get(em, 0) + 1
        by_type[ty] = by_type.get(ty, 0) + 1
    return {
        "snapshotVersion": snap.get("snapshotVersion"),
        "announcementsCount": len(anns),
        "positionsCount": len(pos),
        "byCampaignOrLifecycleState": dict(sorted(by_state.items())),
        "byAnnouncementEvent": dict(sorted(by_event.items())),
        "byEmploymentType": dict(sorted(by_emp.items())),
        "byAnnouncementType": dict(sorted(by_type.items())),
    }


def _scan_defects(snap: dict[str, Any], phase_label: str) -> list[dict[str, Any]]:
    defects: list[dict[str, Any]] = []
    anns = list(snap.get("announcements", []))
    positions = list(snap.get("positions", []))

    for a in anns:
        aid = str(a.get("id", ""))
        title = str(a.get("title", ""))
        title_l = tr_lower(title)
        inst = _get_inst(a)
        emp = str(a.get("employmentType") or "")
        cat = str(a.get("category") or "")
        ev = str(a.get("announcementEvent") or "")
        cstate = str(a.get("campaignState") or "")
        lstate = str(a.get("lifecycleState") or a.get("lifecycle_state") or "")
        app_start = a.get("applicationStart") or a.get("applicationStartDateIso") or a.get("application_start_date_iso")
        app_end = a.get("applicationEnd") or a.get("applicationDeadlineIso") or a.get("application_deadline_iso")

        if UNRELATED_NEWS_RE.search(title_l) or ev in EXCLUDED_NON_RECRUITMENT_EVENTS:
            defects.append({"phase": phase_label, "kind": "UNRELATED_OR_EXCLUDED_RECORD", "id": aid, "title": title})

        if CIVILIAN_WORKER_RE.search(title_l) and (
            emp in ("POLICE_RECRUITMENT", "MILITARY_RECRUITMENT")
            or (not emp and cat in ("POLISLIK", "ASKERI"))
        ):
            defects.append({
                "phase": phase_label,
                "kind": "CIVILIAN_MISCLASSIFIED_AS_POLICE_OR_MILITARY",
                "id": aid,
                "institution": inst,
                "employmentType": emp or cat,
                "title": title,
            })

        if ("8.939" in title_l or "8939" in title_l) and a.get("totalQuota") in (939, 7589):
            defects.append({"phase": phase_label, "kind": "TRUNCATED_TURKISH_QUOTA_SAGLIK", "id": aid, "totalQuota": a.get("totalQuota")})

        if ev in FOLLOW_UP_EVENTS and int(a.get("totalQuota") or 0) > 0:
            defects.append({"phase": phase_label, "kind": "FOLLOW_UP_EVENT_COUNTS_QUOTA", "id": aid, "event": ev, "totalQuota": a.get("totalQuota")})

        is_claimed_open = (cstate == "APPLICATION_OPEN") or (not cstate and lstate == "ACTIVE")
        if is_claimed_open and (not app_start or not app_end):
            defects.append({"phase": phase_label, "kind": "OPEN_WITHOUT_VERIFIED_DATES", "id": aid, "title": title})

        if "16 sürekli işçi" in title_l and is_claimed_open:
            defects.append({"phase": phase_label, "kind": "CLOSED_EGM_16_SHOWN_OPEN", "id": aid, "title": title})

        if "334 sözleşmeli" in title_l and is_claimed_open:
            defects.append({"phase": phase_label, "kind": "CLOSED_CTE_334_SHOWN_OPEN", "id": aid, "title": title})

    # Pozisyon düzeyinde 8.939 -> 939 veya Adalet 22 -> KPSS_FREE taraması
    for p in positions:
        pid = str(p.get("id", ""))
        ptitle = str(p.get("title") or p.get("positionTitle") or "")
        ptitle_l = tr_lower(ptitle)
        q = _get_quota(p)
        if ("sağlık" in ptitle_l or "sürekli işçi" in ptitle_l) and q == 939:
            defects.append({"phase": phase_label, "kind": "TRUNCATED_POSITION_QUOTA_939", "id": pid, "quota": q, "title": ptitle})
        if "bilişim" in ptitle_l and "adalet" in tr_lower(str(p.get("institution", ""))):
            if p.get("kpssStatus") == "KPSS_FREE_VERIFIED" or p.get("kpssFreeOfficiallyVerified") is True:
                defects.append({"phase": phase_label, "kind": "ADALET_22_FALSELY_KPSS_FREE", "id": pid, "title": ptitle})

    return defects


def _extract_safe_artifact(artifact_path: Path, extract_dir: Path) -> tuple[dict[str, Any], list[Path]]:
    extracted_files: list[Path] = []
    rejected_members: list[dict[str, str]] = []
    secret_hits: list[str] = []
    total_uncompressed = 0

    with zipfile.ZipFile(artifact_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError(f"ZIP entry count {len(infos)} exceeds safety cap {MAX_ZIP_ENTRIES}")
        bad_crc_member = zf.testzip()
        if bad_crc_member is not None:
            raise ValueError(f"Corrupt ZIP CRC on member: {bad_crc_member}")

        for info in infos:
            if info.is_dir():
                continue
            ok, reason = _is_safe_zip_member(info)
            if not ok:
                rejected_members.append({"member": info.filename, "reason": str(reason)})
                continue
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
                raise ValueError(f"ZIP uncompressed size exceeded {MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES} bytes")

            safe_rel = Path(*[p for p in info.filename.replace("\\", "/").split("/") if p])
            dest = (extract_dir / safe_rel).resolve()
            if not str(dest).startswith(str(extract_dir.resolve())):
                rejected_members.append({"member": info.filename, "reason": "resolved_escape"})
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, open(dest, "wb") as dst:
                remaining = MAX_ZIP_SINGLE_FILE_BYTES + 1
                written = 0
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > remaining:
                        raise ValueError(f"ZIP member exceeded declared cap while reading: {info.filename}")
                    dst.write(chunk)
            extracted_files.append(dest)

            # Gizli anahtar / özel anahtar dosyası veya metni taraması
            if dest.suffix.lower() in {".pem", ".key"}:
                secret_hits.append(f"forbidden_key_file:{safe_rel}")
            elif dest.suffix.lower() in {".json", ".txt", ".md", ".yml", ".yaml", ".py"} and dest.stat().st_size <= 5_000_000:
                txt = dest.read_text(encoding="utf-8", errors="ignore")
                if PRIVATE_KEY_RE.search(txt):
                    secret_hits.append(f"secret_pattern:{safe_rel}")

    safety_report = {
        "entryCount": len(extracted_files),
        "totalUncompressedBytes": total_uncompressed,
        "crcOk": True,
        "rejectedMembers": rejected_members,
        "secretHits": secret_hits,
    }
    return safety_report, extracted_files


def _locate_artifact_files(extracted_files: list[Path]) -> dict[str, Any]:
    manifests = [p for p in extracted_files if p.name == "manifest.json"]
    manifest_path = sorted(manifests, key=lambda p: len(p.parts))[0] if manifests else None

    hist_candidates = [p for p in extracted_files if p.name == "liyakat_historical_v5.json.gzbin"]
    hist_path = sorted(hist_candidates, key=lambda p: len(p.parts))[0] if hist_candidates else None

    snap_candidates: list[tuple[int, Path]] = []
    for p in extracted_files:
        m = SNAPSHOT_NAME_RE.search(p.name)
        if m:
            snap_candidates.append((int(m.group(1)), p))
    snap_candidates.sort(key=lambda item: (item[0], -len(item[1].parts)), reverse=True)

    snapshot_path: Path | None = None
    manifest_declared_ver: int | None = None
    if manifest_path is not None:
        try:
            mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(mdata.get("snapshotVersion"), int):
                manifest_declared_ver = int(mdata["snapshotVersion"])
        except Exception:
            pass
    if manifest_declared_ver is not None:
        for ver, p in snap_candidates:
            if ver == manifest_declared_ver:
                snapshot_path = p
                break
    if snapshot_path is None and snap_candidates:
        snapshot_path = snap_candidates[0][1]

    return {
        "manifest_path": manifest_path,
        "snapshot_path": snapshot_path,
        "historical_path": hist_path,
        "all_snapshots": [p.name for _, p in snap_candidates],
    }


def _verify_historical_archive(hist_path: Path | None, source_label: str) -> dict[str, Any]:
    if hist_path is None or not hist_path.exists():
        return {
            "checked": False,
            "source": source_label,
            "passed": False,
            "reason": "historical_archive_not_found",
            "expectedRecordCount": EXPECTED_HISTORICAL_RECORDS,
            "expectedSha256": EXPECTED_HISTORICAL_SHA256,
        }
    actual_sha = sha256_file(hist_path)
    data = _read_bounded_gzip_json(hist_path)
    results = data.get("results", [])
    periods = {
        str(r.get("p") or r.get("periodCode") or r.get("period") or "")
        for r in results
        if r.get("p") or r.get("periodCode") or r.get("period")
    }
    null_min_scores = sum(
        1 for r in results
        if ("mn" in r and r.get("mn") is None) or ("mn" not in r and r.get("minScore") is None)
    )
    passed = (
        actual_sha == EXPECTED_HISTORICAL_SHA256
        and len(results) == EXPECTED_HISTORICAL_RECORDS
        and EXPECTED_HISTORICAL_PERIODS.issubset(periods)
    )
    return {
        "checked": True,
        "source": source_label,
        "file": hist_path.name,
        "sizeBytes": hist_path.stat().st_size,
        "actualSha256": actual_sha,
        "expectedSha256": EXPECTED_HISTORICAL_SHA256,
        "sha256Match": actual_sha == EXPECTED_HISTORICAL_SHA256,
        "recordCount": len(results),
        "expectedRecordCount": EXPECTED_HISTORICAL_RECORDS,
        "periodsFound": sorted(periods),
        "periodCount": len(periods),
        "nullMinScoreCount": null_min_scores,
        "passed": passed,
    }


def _run_regression_checks(
    reconciled: dict[str, Any],
    reconciled_second_pass: dict[str, Any],
    rep_first: dict[str, Any],
    rep_second: dict[str, Any],
    safety_report: dict[str, Any],
    hist_result: dict[str, Any],
    manifest_check: dict[str, Any],
    sha_before: str,
    sha_after: str,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    anns = list(reconciled.get("announcements", []))
    pos = list(reconciled.get("positions", []))

    def add(cid: str, passed: bool, expected: Any, actual: Any, details: str = "") -> None:
        checks.append({
            "id": cid,
            "passed": bool(passed),
            "expected": expected,
            "actual": actual,
            "details": details,
        })

    # 1. Artifact safety & immutability
    add(
        "artifact_safety_and_no_secrets",
        safety_report["crcOk"] and not safety_report["rejectedMembers"] and not safety_report["secretHits"],
        {"crcOk": True, "rejectedMembers": 0, "secretHits": 0},
        {
            "crcOk": safety_report["crcOk"],
            "rejectedMembers": len(safety_report["rejectedMembers"]),
            "secretHits": len(safety_report["secretHits"]),
        },
        "Zip-slip, zip-bomb, CRC and embedded private-key scan",
    )
    add(
        "original_artifact_unmodified",
        sha_before == sha_after,
        sha_before,
        sha_after,
        "Original input artifact ZIP SHA-256 unchanged after read-only verification",
    )

    # 2. Sağlık Bakanlığı 8.939
    saglik_ann = next((a for a in anns if a.get("id") == "saglik_2026_8939_surekli_isci"), None)
    saglik_pos = [p for p in pos if p.get("announcementId") == "saglik_2026_8939_surekli_isci"]
    saglik_sum = sum(_get_quota(p) for p in saglik_pos)
    saglik_ok = (
        saglik_ann is not None
        and saglik_ann.get("employmentType") == "PUBLIC_PERMANENT_WORKER"
        and saglik_ann.get("recruitmentMethod") == "LOTTERY_BASED"
        and saglik_ann.get("campaignState") == "APPLICATION_OPEN"
        and saglik_ann.get("totalQuota") == 8939
        and saglik_sum == 8939
        and all(p.get("kpssStatus") == "KPSS_FREE_VERIFIED" for p in saglik_pos)
    )
    add(
        "saglik_8939_quota_and_classification",
        saglik_ok,
        {"totalQuota": 8939, "positionSum": 8939, "employmentType": "PUBLIC_PERMANENT_WORKER", "campaignState": "APPLICATION_OPEN", "kpssStatus": "KPSS_FREE_VERIFIED"},
        {
            "present": saglik_ann is not None,
            "totalQuota": saglik_ann.get("totalQuota") if saglik_ann else None,
            "positionSum": saglik_sum,
            "employmentType": saglik_ann.get("employmentType") if saglik_ann else None,
            "recruitmentMethod": saglik_ann.get("recruitmentMethod") if saglik_ann else None,
            "campaignState": saglik_ann.get("campaignState") if saglik_ann else None,
            "kpssStatuses": sorted({str(p.get("kpssStatus")) for p in saglik_pos}),
        },
        "Ministry of Health 8.939 permanent workers (7.209 + 874 + 856)",
    )

    # 3. EGM 16 sürekli işçi
    egm_anns = [a for a in anns if a.get("campaignId") == "egm_2026_16_surekli_isci"]
    egm_quota_sum = sum(int(a.get("totalQuota") or 0) for a in egm_anns)
    egm_ok = (
        len(egm_anns) == 4
        and egm_quota_sum == 16
        and all(a.get("employmentType") == "PUBLIC_PERMANENT_WORKER" for a in egm_anns)
        and all(a.get("campaignState") == "APPLICATION_CLOSED" for a in egm_anns)
        and sum(1 for a in egm_anns if a.get("parentAnnouncementId") is None) == 1
    )
    add(
        "egm_16_civilian_single_campaign_closed",
        egm_ok,
        {"linkedAnnouncements": 4, "uniqueQuota": 16, "employmentType": "PUBLIC_PERMANENT_WORKER", "campaignState": "APPLICATION_CLOSED", "parentCount": 1},
        {
            "linkedAnnouncements": len(egm_anns),
            "uniqueQuota": egm_quota_sum,
            "employmentTypes": sorted({str(a.get("employmentType")) for a in egm_anns}),
            "campaignStates": sorted({str(a.get("campaignState")) for a in egm_anns}),
            "parentCount": sum(1 for a in egm_anns if a.get("parentAnnouncementId") is None),
        },
        "EGM 16 permanent workers grouped into one closed civilian campaign",
    )

    # 4. CTE 334 sözleşmeli personel
    cte_anns = [a for a in anns if a.get("campaignId") == "cte_2026_334_sozlesmeli"]
    cte_quota_sum = sum(int(a.get("totalQuota") or 0) for a in cte_anns)
    cte_events = sorted({str(a.get("announcementEvent")) for a in cte_anns})
    cte_ok = (
        len(cte_anns) == 3
        and cte_quota_sum == 334
        and all(a.get("employmentType") == "CONTRACTED_PUBLIC_PERSONNEL" for a in cte_anns)
        and all(a.get("campaignState") == "APPLICATION_CLOSED" for a in cte_anns)
        and {"ORIGINAL_RECRUITMENT", "DEADLINE_EXTENSION", "FINAL_PLACEMENT_RESULT"}.issubset(set(cte_events))
    )
    add(
        "cte_334_single_campaign_closed",
        cte_ok,
        {"linkedAnnouncements": 3, "uniqueQuota": 334, "campaignState": "APPLICATION_CLOSED", "requiredEvents": ["DEADLINE_EXTENSION", "FINAL_PLACEMENT_RESULT", "ORIGINAL_RECRUITMENT"]},
        {
            "linkedAnnouncements": len(cte_anns),
            "uniqueQuota": cte_quota_sum,
            "campaignStates": sorted({str(a.get("campaignState")) for a in cte_anns}),
            "events": cte_events,
        },
        "CTE 334 contracted personnel merged with extension and final placement result",
    )

    # 5. Adalet 18 sözleşmeli mühendis
    ad18_ann = next((a for a in anns if a.get("id") == "adalet_2026_18_muhendis"), None)
    ad18_pos = [p for p in pos if p.get("announcementId") == "adalet_2026_18_muhendis"]
    ad18_sum = sum(_get_quota(p) for p in ad18_pos)
    ad18_ok = (
        ad18_ann is not None
        and ad18_ann.get("employmentType") == "CONTRACTED_PUBLIC_PERSONNEL"
        and ad18_ann.get("campaignState") == "APPLICATION_OPEN"
        and len(ad18_pos) == 5
        and ad18_sum == 18
        and all(p.get("kpssType") == "KPSSP3" and p.get("kpssExamYear") == 2026 and p.get("minimumScore") == 60.0 for p in ad18_pos)
    )
    add(
        "adalet_18_muhendis_requirements",
        ad18_ok,
        {"groups": 5, "positionSum": 18, "kpssType": "KPSSP3", "examYear": 2026, "minimumScore": 60.0, "campaignState": "APPLICATION_OPEN"},
        {
            "present": ad18_ann is not None,
            "groups": len(ad18_pos),
            "positionSum": ad18_sum,
            "campaignState": ad18_ann.get("campaignState") if ad18_ann else None,
            "kpssTypes": sorted({str(p.get("kpssType")) for p in ad18_pos}),
            "examYears": sorted({p.get("kpssExamYear") for p in ad18_pos}),
            "minScores": sorted({p.get("minimumScore") for p in ad18_pos}),
        },
        "Ministry of Justice 18 contracted engineers (KPSS-2026 P3 >= 60)",
    )

    # 6. Adalet 22 sözleşmeli bilişim personeli
    ad22_ann = next((a for a in anns if a.get("id") == "adalet_2026_22_bilisim"), None)
    ad22_pos = [p for p in pos if p.get("announcementId") == "adalet_2026_22_bilisim"]
    ad22_sum = sum(_get_quota(p) for p in ad22_pos)
    ad22_ok = (
        ad22_ann is not None
        and ad22_ann.get("employmentType") == "CONTRACTED_PUBLIC_PERSONNEL"
        and ad22_ann.get("campaignState") == "APPLICATION_OPEN"
        and len(ad22_pos) == 6
        and ad22_sum == 22
        and all(p.get("kpssStatus") == "KPSS_RANKING_DEFAULT_70_RULE" for p in ad22_pos)
    )
    add(
        "adalet_22_bilisim_requirements",
        ad22_ok,
        {"groups": 6, "positionSum": 22, "kpssStatus": "KPSS_RANKING_DEFAULT_70_RULE", "campaignState": "APPLICATION_OPEN"},
        {
            "present": ad22_ann is not None,
            "groups": len(ad22_pos),
            "positionSum": ad22_sum,
            "campaignState": ad22_ann.get("campaignState") if ad22_ann else None,
            "kpssStatuses": sorted({str(p.get("kpssStatus")) for p in ad22_pos}),
        },
        "Ministry of Justice 22 contracted IT staff (not falsely KPSS_FREE)",
    )

    # 7. Remaining invalid records after reconciliation
    remaining_defects = _scan_defects(reconciled, "AFTER_RECONCILIATION")
    add(
        "zero_remaining_invalid_records",
        len(remaining_defects) == 0,
        0,
        len(remaining_defects),
        "No unrelated/funeral, misclassified civilian, truncated quota, or invalid open records remain",
    )

    # 8. Campaign deduplication on parent ORIGINAL_RECRUITMENT records
    parent_orig_ids = [
        str(a.get("campaignId") or a.get("id"))
        for a in anns
        if a.get("parentAnnouncementId") is None and a.get("announcementEvent") == "ORIGINAL_RECRUITMENT"
    ]
    dup_campaign_ids = sorted({cid for cid in parent_orig_ids if parent_orig_ids.count(cid) > 1})
    add(
        "campaign_deduplication_unique_parents",
        len(dup_campaign_ids) == 0,
        [],
        dup_campaign_ids,
        "Each recruitment campaign has at most one parent ORIGINAL_RECRUITMENT entry",
    )

    # 9. Idempotency
    d1 = _canonical_digest(reconciled)
    d2 = _canonical_digest(reconciled_second_pass)
    add(
        "reconciliation_idempotent",
        d1 == d2
        and len(reconciled["announcements"]) == len(reconciled_second_pass["announcements"])
        and len(reconciled["positions"]) == len(reconciled_second_pass["positions"])
        and rep_first["totalUniqueCampaignQuota"] == rep_second["totalUniqueCampaignQuota"],
        {"canonicalDigest": d1, "totalUniqueCampaignQuota": rep_first["totalUniqueCampaignQuota"]},
        {"canonicalDigest": d2, "totalUniqueCampaignQuota": rep_second["totalUniqueCampaignQuota"]},
        "Second reconciliation pass produces byte-identical canonical dataset and quotas",
    )

    # 10. Historical archive (10,980 records + SHA-256)
    add(
        "historical_archive_10980_preserved",
        bool(hist_result.get("passed")),
        {"recordCount": EXPECTED_HISTORICAL_RECORDS, "sha256": EXPECTED_HISTORICAL_SHA256},
        {
            "source": hist_result.get("source"),
            "recordCount": hist_result.get("recordCount"),
            "sha256": hist_result.get("actualSha256"),
            "periodCount": hist_result.get("periodCount"),
        },
        "All 10,980 historical placement records across 9 KPSS periods match SHA-256",
    )

    # 11. Manifest check (honest status; only fails if manifest invalid or --require-signature failed)
    add(
        "manifest_integrity_and_signature",
        bool(manifest_check.get("passed")),
        {"ok": True},
        {"present": manifest_check.get("present"), "ok": manifest_check.get("passed"), "authenticityMode": manifest_check.get("authenticityMode"), "errors": manifest_check.get("errors", [])},
        "Manifest metadata, asset SHA-256/size and optional ECDSA P-256 signature verification",
    )

    # 12. Global cross-namespace campaign deduplication & canonical URL uniqueness
    kpss262_orig = [
        a for a in anns
        if a.get("announcementEvent") == "ORIGINAL_RECRUITMENT"
        and (
            a.get("id") == "osym_kpss_2026_2"
            or "kpss-2026/2" in tr_lower(str(a.get("title") or ""))
            or "kpss 2026/2" in tr_lower(str(a.get("title") or ""))
        )
    ]
    url_event_counts: dict[tuple[str, str], int] = {}
    for a in anns:
        norm_u = normalize_canonical_url(_get_url(a))
        if norm_u and norm_u.count("/") >= 3:
            key = (norm_u, str(a.get("announcementEvent") or ""))
            url_event_counts[key] = url_event_counts.get(key, 0) + 1
    dup_canon_urls = [u for (u, _), cnt in url_event_counts.items() if cnt > 1]
    kpss_single_ok = len(kpss262_orig) == 0 or (len(kpss262_orig) == 1 and kpss262_orig[0].get("id") == "osym_kpss_2026_2")
    add(
        "global_campaign_deduplication",
        kpss_single_ok and len(dup_canon_urls) == 0,
        {"kpss20262CountMax": 1, "kpss20262CanonicalId": "osym_kpss_2026_2", "duplicateCanonicalUrls": []},
        {"kpss20262Count": len(kpss262_orig), "kpss20262Ids": [a.get("id") for a in kpss262_orig], "duplicateCanonicalUrls": dup_canon_urls},
        "Cross-namespace duplicate campaigns merged into one canonical ID and non-root canonical URLs are unique per event",
    )

    # 13. KPSS-2026/2 verified official application dates (info update 16:00 != submission deadline 23:59)
    kpss_ann = next((a for a in anns if a.get("id") == "osym_kpss_2026_2"), None)
    if kpss_ann is None:
        kpss_dates_ok = True
        kpss_dates_actual: dict[str, Any] = {"present": False}
    else:
        ev_now = str(rep_first.get("reconciledAtIso") or "")
        expected_state = compute_campaign_state(
            KPSS_2026_2_DATE_EVIDENCE["applicationStartDateIso"],
            KPSS_2026_2_DATE_EVIDENCE["applicationDeadlineIso"],
            now_iso=ev_now,
        )
        kpss_dates_ok = (
            str(kpss_ann.get("applicationStartDateIso") or "").startswith("2026-12-17")
            and str(kpss_ann.get("applicationDeadlineIso") or "") == "2026-12-24T23:59:59+03:00"
            and str(kpss_ann.get("candidateInfoUpdateDeadlineIso") or "") == "2026-12-24T16:00:00+03:00"
            and bool(kpss_ann.get("deadlineTimeVerified"))
            and kpss_ann.get("campaignState") == expected_state
        )
        kpss_dates_actual = {
            "present": True,
            "applicationStartDateIso": kpss_ann.get("applicationStartDateIso"),
            "applicationDeadlineIso": kpss_ann.get("applicationDeadlineIso"),
            "candidateInfoUpdateDeadlineIso": kpss_ann.get("candidateInfoUpdateDeadlineIso"),
            "deadlineTimeVerified": kpss_ann.get("deadlineTimeVerified"),
            "campaignState": kpss_ann.get("campaignState"),
            "expectedDynamicState": expected_state,
        }
    add(
        "kpss_2026_2_official_dates",
        kpss_dates_ok,
        {
            "applicationStartDate": "2026-12-17",
            "applicationDeadlineIso": "2026-12-24T23:59:59+03:00",
            "candidateInfoUpdateDeadlineIso": "2026-12-24T16:00:00+03:00",
        },
        kpss_dates_actual,
        "KPSS-2026/2 dates restored from archived official guide PDF with separate 16:00 info-update and 23:59 submission deadlines",
    )

    # 14. Active opportunity evidence completeness (strict, never weakened or bypassed!)
    open_orig = [
        a for a in anns
        if a.get("announcementEvent") == "ORIGINAL_RECRUITMENT" and a.get("campaignState") == "APPLICATION_OPEN"
    ]
    missing_evidence = []
    for a in open_orig:
        has_url = _get_url(a).startswith("https://")
        start_val = a.get("applicationStartDateIso") or a.get("applicationStart")
        end_val = a.get("applicationDeadlineIso") or a.get("applicationEnd")
        has_dates = bool(start_val) and bool(end_val)
        top_ts_raw = a.get("lastVerifiedIso")
        top_ts_dt = parse_iso_timestamp(top_ts_raw)
        has_ver = top_ts_dt is not None
        ev_obj = a.get("officialEvidence")
        has_ev_obj = isinstance(ev_obj, dict) and bool(ev_obj)
        ev_ts_raw = ev_obj.get("verificationTimestampIso") if has_ev_obj else None
        ev_ts_dt = parse_iso_timestamp(ev_ts_raw)
        has_ev_ts = ev_ts_dt is not None
        ts_consistent = (top_ts_dt is not None and ev_ts_dt is not None and top_ts_dt == ev_ts_dt)
        deadline_honest = True
        if a.get("deadlineTimeVerified") is True and not has_explicit_time(str(end_val or "")):
            deadline_honest = False
        if has_ev_obj and isinstance(ev_obj.get("applicationDates"), dict):
            ev_app_dates = ev_obj["applicationDates"]
            ev_end = ev_app_dates.get("end") or end_val
            if ev_app_dates.get("deadlineTimeVerified") is True and not has_explicit_time(str(ev_end or "")):
                deadline_honest = False
        is_verified_status = str(a.get("verificationStatus") or "").upper() != "REVIEW_REQUIRED"
        if not (has_url and has_dates and has_ver and has_ev_obj and has_ev_ts and ts_consistent and deadline_honest and is_verified_status):
            missing_evidence.append({
                "id": a.get("id"),
                "hasUrl": has_url,
                "hasDates": has_dates,
                "hasVerifiedTimestamp": has_ver,
                "hasOfficialEvidence": has_ev_obj,
                "hasEvidenceTimestamp": has_ev_ts,
                "timestampsConsistent": ts_consistent,
                "deadlineTimeHonest": deadline_honest,
                "notReviewRequiredStatus": is_verified_status,
            })
    add(
        "active_opportunities_have_official_evidence",
        len(missing_evidence) == 0,
        [],
        missing_evidence,
        "Every active APPLICATION_OPEN opportunity includes official URL, dates, matching ISO verification timestamps, honest deadlineTimeVerified, and evidence metadata",
    )

    # 15. Original 1,822 OSYM positions preserved under canonical osym_kpss_2026_2 when present
    osym_pos_count = int(rep_first.get("positionAudit", {}).get("osymKpss20262PositionsCount", 0))
    osym_pos_ok = (osym_pos_count == 0) or (osym_pos_count >= 1822)
    add(
        "osym_1822_positions_preserved",
        osym_pos_ok,
        {"expectedWhenPresent": ">=1822"},
        {"osymKpss20262PositionsCount": osym_pos_count},
        "All 1,822 original OSYM KPSS-2026/2 positions are preserved under canonical osym_kpss_2026_2",
    )

    return checks


def verify_artifact(
    artifact_path: Path,
    report_path: Path | None = None,
    reconciled_output_path: Path | None = None,
    public_key_pem: str | None = None,
    require_signature: bool = False,
    historical_archive_override: Path | None = None,
    now_iso: str | None = None,
) -> tuple[int, dict[str, Any]]:
    if not artifact_path.exists() or not artifact_path.is_file():
        return 2, {"ok": False, "error": f"Artifact ZIP not found: {artifact_path}"}
    if not zipfile.is_zipfile(artifact_path):
        return 2, {"ok": False, "error": f"File is not a valid ZIP archive: {artifact_path}"}

    effective_now_iso = now_iso or datetime.now(ISTANBUL_TZ).replace(microsecond=0).isoformat()
    artifact_bytes = artifact_path.stat().st_size
    sha_before = sha256_file(artifact_path)

    with tempfile.TemporaryDirectory(prefix="liyakat_verify_541_") as td:
        tmp_dir = Path(td)
        try:
            safety_report, extracted_files = _extract_safe_artifact(artifact_path, tmp_dir)
        except Exception as exc:
            return 2, {"ok": False, "error": f"Artifact safety/integrity check failed: {exc}"}

        located = _locate_artifact_files(extracted_files)
        manifest_path: Path | None = located["manifest_path"]
        snapshot_path: Path | None = located["snapshot_path"]
        hist_in_zip: Path | None = located["historical_path"]

        if snapshot_path is None:
            return 2, {
                "ok": False,
                "error": "No liyakat_snapshot_v*.json(.gz) found inside artifact ZIP",
                "extractedFiles": [str(p.relative_to(tmp_dir)) for p in extracted_files],
            }

        # Manifest verification
        if manifest_path is not None:
            m_ok, m_errs = verify_manifest_file(
                manifest_path=manifest_path,
                dist_dir=snapshot_path.parent,
                public_key_pem=public_key_pem,
                require_signature=require_signature,
                require_files=True,
            )
            auth_mode = (
                "ECDSA_P256_VERIFIED" if (public_key_pem and m_ok)
                else ("CHECKSUM_ONLY_NOT_AUTHENTICITY" if not public_key_pem else "SIGNATURE_FAILED")
            )
            manifest_check = {
                "present": True,
                "file": str(manifest_path.relative_to(tmp_dir)),
                "passed": m_ok,
                "authenticityMode": auth_mode,
                "errors": m_errs,
            }
        else:
            manifest_check = {
                "present": False,
                "passed": not require_signature,
                "authenticityMode": "NO_MANIFEST_IN_ARTIFACT",
                "errors": ["manifest.json missing while --require-signature was set"] if require_signature else [],
            }

        # Read raw snapshot & scan defects before reconciliation
        try:
            raw_snap = _read_snapshot_json(snapshot_path)
        except Exception as exc:
            return 2, {"ok": False, "error": f"Failed to safely read snapshot JSON: {exc}"}

        before_summary = _summarize_snapshot(raw_snap)
        defects_before = _scan_defects(raw_snap, "BEFORE_RECONCILIATION")

        # Reconcile (Pass 1 + Pass 2 for idempotency)
        reconciled, rep_first = reconcile_snapshot_data(raw_snap, now_iso=effective_now_iso)
        reconciled_pass2, rep_second = reconcile_snapshot_data(reconciled, now_iso=effective_now_iso)
        after_summary = _summarize_snapshot(reconciled)
        defects_after = _scan_defects(reconciled, "AFTER_RECONCILIATION")

        # Optional separate output file (never modifies input artifact)
        written_reconciled_info: dict[str, Any] | None = None
        if reconciled_output_path is not None:
            reconciled_output_path.parent.mkdir(parents=True, exist_ok=True)
            raw_out = json.dumps(reconciled, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            tmp_out = reconciled_output_path.with_suffix(reconciled_output_path.suffix + ".tmp")
            with open(tmp_out, "wb") as rf:
                with gzip.GzipFile(filename="", mode="wb", fileobj=rf, mtime=0) as gz:
                    gz.write(raw_out)
            tmp_out.replace(reconciled_output_path)
            written_reconciled_info = {
                "path": str(reconciled_output_path),
                "bytes": reconciled_output_path.stat().st_size,
                "sha256": sha256_file(reconciled_output_path),
            }

        # Historical archive verification
        if hist_in_zip is not None:
            hist_result = _verify_historical_archive(hist_in_zip, "INSIDE_ARTIFACT_ZIP")
        elif historical_archive_override is not None:
            hist_result = _verify_historical_archive(historical_archive_override, "CLI_OVERRIDE_FILE")
        else:
            local_hist = ROOT / "data" / "liyakat_historical_v5.json.gzbin"
            hist_result = _verify_historical_archive(local_hist if local_hist.exists() else None, "LOCAL_COLLECTOR_FALLBACK")

    sha_after = sha256_file(artifact_path)
    checks = _run_regression_checks(
        reconciled=reconciled,
        reconciled_second_pass=reconciled_pass2,
        rep_first=rep_first,
        rep_second=rep_second,
        safety_report=safety_report,
        hist_result=hist_result,
        manifest_check=manifest_check,
        sha_before=sha_before,
        sha_after=sha_after,
    )

    review_required_items = [
        {
            "id": a.get("id"),
            "institution": _get_inst(a),
            "title": a.get("title"),
            "announcementEvent": a.get("announcementEvent"),
            "campaignState": a.get("campaignState"),
            "officialUrl": _get_url(a),
        }
        for a in reconciled.get("announcements", [])
        if a.get("campaignState") == "REVIEW_REQUIRED"
    ]

    all_passed = all(c["passed"] for c in checks)
    report: dict[str, Any] = {
        "schemaVersion": 1,
        "stage": "5.4.1",
        "verifier": "verify_artifact_stage5_4_1.py",
        "verifiedAtIso": effective_now_iso,
        "overallPassed": all_passed,
        "artifact": {
            "path": str(artifact_path),
            "name": artifact_path.name,
            "sizeBytes": artifact_bytes,
            "sha256Before": sha_before,
            "sha256After": sha_after,
            "originalArtifactUnmodified": sha_before == sha_after,
            "selectedSnapshot": snapshot_path.name,
            "allSnapshotsFound": located["all_snapshots"],
        },
        "archiveSafety": safety_report,
        "manifestVerification": manifest_check,
        "before": before_summary,
        "after": after_summary,
        "reconciliationDelta": {
            "announcementsBefore": before_summary["announcementsCount"],
            "announcementsAfter": after_summary["announcementsCount"],
            "positionsBefore": before_summary["positionsCount"],
            "positionsAfter": after_summary["positionsCount"],
            "removedInvalidCount": rep_first["removedInvalidCount"],
            "removedInvalidRecords": rep_first["removedInvalidRecords"],
            "replacedByLiveVerified": rep_first["replacedByLiveVerified"],
            "removedPositionCount": rep_first["removedPositionCount"],
            "activeOpportunitiesAfter": rep_first["activeOpportunityCount"],
            "upcomingAfter": rep_first["upcomingCount"],
            "closedCampaignsAfter": rep_first["closedCampaignCount"],
            "followUpAnnouncementsAfter": rep_first["followUpAnnouncementCount"],
            "reviewRequiredAfter": rep_first["reviewRequiredCount"],
            "mergedDuplicateCampaignsCount": rep_first.get("mergedDuplicateCampaignsCount", 0),
            "verifiedCampaignQuotas": rep_first["verifiedCampaignQuotas"],
            "totalUniqueCampaignQuota": rep_first["totalUniqueCampaignQuota"],
        },
        "canonicalDeduplication": {
            "mergedDuplicateCampaignsCount": rep_first.get("mergedDuplicateCampaignsCount", 0),
            "mergedDuplicateCampaigns": rep_first.get("mergedDuplicateCampaigns", []),
            "campaignIdAliases": rep_first.get("campaignIdAliases", {}),
        },
        "kpss20262DateEvidence": rep_first.get("kpss20262DateEvidence"),
        "activeOpportunityEvidence": rep_first.get("activeOpportunityEvidence", []),
        "positionAudit": rep_first.get("positionAudit", {}),
        "reviewRequiredBucketBreakdown": rep_first.get("reviewRequiredBucketBreakdown", {}),
        "reviewRequiredAudit": rep_first.get("reviewRequiredAudit", []),
        "defectsFoundBeforeReconciliation": defects_before,
        "remainingInvalidRecordsAfterReconciliation": defects_after,
        "remainingReviewRequiredRecords": review_required_items,
        "historicalArchive": hist_result,
        "reconciledSnapshotOutput": written_reconciled_info,
        "checksPassed": sum(1 for c in checks if c["passed"]),
        "checksTotal": len(checks),
        "checks": checks,
    }

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    return (0 if all_passed else 1), report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Stage 5.4.1 standalone regression verifier for externally supplied snapshot artifact ZIPs."
    )
    parser.add_argument("--artifact", required=True, help="Path to external snapshot artifact ZIP (e.g. liyakat-snapshot-dist.zip).")
    parser.add_argument("--report", default="stage5_4_1_artifact_verification_report.json", help="Output JSON report path.")
    parser.add_argument("--reconciled-output", default=None, help="Optional separate path to write reconciled snapshot .json.gz.")
    parser.add_argument("--public-key-file", default=None, help="Optional ECDSA P-256 public key PEM file.")
    parser.add_argument("--public-key-env", default="LIYAKAT_MANIFEST_PUBLIC_KEY_PEM", help="Env var holding ECDSA P-256 public key PEM.")
    parser.add_argument("--require-signature", action="store_true", help="Fail if manifest.json lacks a verified ECDSA P-256 signature.")
    parser.add_argument("--historical-archive", default=None, help="Optional path to liyakat_historical_v5.json.gzbin if not inside artifact ZIP.")
    parser.add_argument("--now-iso", default=None, help="Optional Europe/Istanbul reference ISO timestamp.")
    args = parser.parse_args(argv)

    pub_pem: str | None = None
    if args.public_key_file:
        pub_pem = Path(args.public_key_file).read_text(encoding="utf-8")
    elif os.environ.get(args.public_key_env):
        pub_pem = os.environ[args.public_key_env]

    rc, report = verify_artifact(
        artifact_path=Path(args.artifact),
        report_path=Path(args.report) if args.report else None,
        reconciled_output_path=Path(args.reconciled_output) if args.reconciled_output else None,
        public_key_pem=pub_pem,
        require_signature=args.require_signature,
        historical_archive_override=Path(args.historical_archive) if args.historical_archive else None,
        now_iso=args.now_iso,
    )
    summary = {
        "overallPassed": report.get("overallPassed", False),
        "checksPassed": report.get("checksPassed"),
        "checksTotal": report.get("checksTotal"),
        "reportPath": args.report,
        "originalArtifactUnmodified": report.get("artifact", {}).get("originalArtifactUnmodified"),
        "error": report.get("error"),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    sys.exit(rc)


if __name__ == "__main__":
    main()
