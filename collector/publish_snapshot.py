#!/usr/bin/env python3
"""
Aşama 5.2: Dinamik, Atomik, Monotonik Sürümlü Snapshot ve İmzalı Manifest Üreticisi.

Özellikler:
- Sabit sürüm/dosya kopyalamaz: önceki manifest/state ile içerik özeti karşılaştırır;
  yalnızca gerçek içerik değişikliğinde sürümü monotonik olarak artırır.
- Dokunulmamış kaynakların özgün `lastVerifiedIso` doğrulama zamanlarını KORUR;
  sadece yeniden paketlendiği için eski kaynak zaman damgalarını ASLA tazelemez.
- Değiştirilemez (immutable) sürüm dosyası üretir: `liyakat_snapshot_v{N}.json.gz`.
- Önceki sürümü `manifest.previous.json` olarak korur (rollback koruması).
- `LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM` ortam değişkeni veya `--private-key-file`
  verilmişse ECDSA P-256 (`SHA256withECDSA`) ile imzalar; yoksa açıkça
  `UNSIGNED_LOCAL_BUILD_CHECKSUM_ONLY` durumunu yazar (SHA-256'yı özgünlük kanıtı saymaz).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DIST_DIR = DATA_DIR / "dist"
DEFAULT_SNAPSHOT = DATA_DIR / "liyakat_snapshot_v3.json.gz"
STATE_PATH = DATA_DIR / "monitor_state.json"
SCHEDULE_PATH = ROOT / "monitoring_schedule.json"
APPROVED_REPO = "mabilgin16/liyakat-monitor"
DEFAULT_BASE_URL = f"https://github.com/{APPROVED_REPO}/releases/latest/download"


def _resolve_historical_asset() -> Path:
    for name in ("liyakat_historical_v5.json.gzbin", "liyakat_historical_v4.json.gzbin"):
        local_candidate = DATA_DIR / name
        if local_candidate.exists():
            return local_candidate
        android_candidate = ROOT.parent / "app" / "src" / "main" / "assets" / "snapshots" / name
        if android_candidate.exists():
            return android_candidate
    return DATA_DIR / "liyakat_historical_v5.json.gzbin"


HIST_ASSET = _resolve_historical_asset()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_content_sha256(snap_data: dict[str, Any]) -> str:
    """generatedAtIso ve snapshotVersion dışındaki gerçek veri içeriğinden deterministik özet üretir."""
    content = {
        "announcements": sorted(
            snap_data.get("announcements", []),
            key=lambda a: str(a.get("id", "")),
        ),
        "positions": sorted(
            snap_data.get("positions", []),
            key=lambda p: str(p.get("id", "")),
        ),
        "qualificationCodes": sorted(
            snap_data.get("qualificationCodes", []),
            key=lambda q: str(q.get("code", "")),
        ),
        "graduationPrograms": sorted(
            snap_data.get("graduationPrograms", []),
            key=lambda g: (str(g.get("educationCategory", "")), str(g.get("programCode", ""))),
        ),
    }
    if snap_data.get("officialNotices"):
        content["officialNotices"] = sorted(snap_data["officialNotices"], key=lambda n: str(n["id"]))
    raw = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _load_previous_manifest(dist_dir: Path) -> dict[str, Any] | None:
    mp = dist_dir / "manifest.json"
    if not mp.exists():
        return None
    try:
        return json.loads(mp.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError("Existing manifest is unreadable; refusing version allocation") from exc


def _build_source_verification_timestamps(
    snap_data: dict[str, Any],
    state: dict[str, Any],
) -> dict[str, str]:
    """
    Kaynak bazlı gerçek doğrulama zamanlarını toplar.
    Yeniden yayınlama nedeniyle eski zaman damgalarını ASLA şu anki zamana çekmez!
    """
    timestamps: dict[str, str] = {}
    for sid, sdata in (state.get("sources") or {}).items():
        ts = sdata.get("last_content_verified_iso") or sdata.get("last_success_iso")
        if ts:
            timestamps[sid] = str(ts)

    for ann in snap_data.get("announcements", []):
        sid = ann.get("sourceId")
        ts = ann.get("lastVerifiedIso") or ann.get("last_verified_iso")
        if sid and ts:
            prev = timestamps.get(sid)
            if prev is None or str(ts) > prev:
                timestamps[sid] = str(ts)

    # Bilinen ÖSYM temel snapshot tarihi yoksa generatedAtIso'yu özgün doğrulama zamanı olarak koru
    if "osym" not in timestamps and snap_data.get("generatedAtIso"):
        timestamps["osym"] = str(snap_data["generatedAtIso"])
    return dict(sorted(timestamps.items()))


def build_publication_manifest(
    snapshot_gz: Path = DEFAULT_SNAPSHOT,
    hist_gz: Path | None = None,
    dist_dir: Path = DIST_DIR,
    base_url: str = DEFAULT_BASE_URL,
    snapshot_version: int | None = None,
    min_app_version: str = "1.0.0",
    change_events_summary: dict[str, int] | None = None,
    state_path: Path = STATE_PATH,
    repository: str = APPROVED_REPO,
    private_key_pem: str | None = None,
    key_id: str = "prod-ecdsa-p256-1",
    allow_unchanged_republish: bool = True,
    require_signing_key: bool = False,
    previous_content_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if require_signing_key and not (private_key_pem and private_key_pem.strip()):
        raise ValueError(
            "Production signing key (LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM) is required "
            "but missing. Refusing to publish an unsigned production manifest."
        )
    dist_dir.mkdir(parents=True, exist_ok=True)
    effective_hist = hist_gz if hist_gz is not None else _resolve_historical_asset()

    with gzip.open(snapshot_gz, "rt", encoding="utf-8") as f:
        snap_data = json.load(f)

    prev_manifest = _load_previous_manifest(dist_dir)
    content_sha = canonical_content_sha256(snap_data)

    if snapshot_version is None:
        if prev_manifest:
            prev_ver = int(prev_manifest.get("snapshotVersion", 0))
            prev_content_sha = prev_manifest.get("contentSha256")
            if prev_content_sha and prev_content_sha == content_sha and allow_unchanged_republish:
                snapshot_version = prev_ver
            else:
                snapshot_version = max(prev_ver + 1, int(snap_data.get("snapshotVersion", 1)))
        else:
            snapshot_version = int(snap_data.get("snapshotVersion", 1))
    else:
        if prev_manifest and snapshot_version < int(prev_manifest.get("snapshotVersion", 0)):
            raise ValueError(
                f"Rollback rejected: requested snapshot_version={snapshot_version} < previous={prev_manifest.get('snapshotVersion')}"
            )

    # A local builder must never rewrite an already allocated snapshot version either.
    if prev_manifest and snapshot_version == prev_manifest.get("snapshotVersion"):
        if prev_manifest.get("contentSha256") != content_sha:
            raise ValueError("Same snapshot version with conflicting content; allocate a new version")
        existing = dist_dir / f"liyakat_snapshot_v{snapshot_version}.json.gz"
        sidecar = dist_dir / "manifest.json.sha256"
        if (not existing.is_file() or sha256_file(existing) != prev_manifest.get("snapshotSha256")
                or existing.stat().st_size != prev_manifest.get("snapshotSizeBytes")
                or not sidecar.is_file()
                or sidecar.read_text(encoding="utf-8").split()[:1] != [sha256_file(dist_dir / "manifest.json")]
                or prev_manifest.get("repository") != repository
                or prev_manifest.get("fullSnapshotUrl") != f"{base_url.rstrip('/')}/{existing.name}"
                or bool(private_key_pem) != bool(prev_manifest.get("signature"))):
            raise ValueError("Existing immutable artifact or signing mode conflict")
        # A changed metadata field, signing key, or archive requires a new snapshot version.
        if effective_hist.exists():
            expected_hist = dist_dir / effective_hist.name
            if (not expected_hist.is_file() or sha256_file(expected_hist) != prev_manifest.get("historicalSha256")
                    or sha256_file(effective_hist) != prev_manifest.get("historicalSha256")):
                raise ValueError("Existing historical archive conflict")
        return prev_manifest
    if (dist_dir / f"liyakat_snapshot_v{snapshot_version}.json.gz").exists():
        raise ValueError("Snapshot version filename already exists; refusing overwrite")

    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"sources": {}}
    schedule = json.loads(SCHEDULE_PATH.read_text(encoding="utf-8")) if SCHEDULE_PATH.exists() else {"sources": []}

    source_summary: dict[str, int] = {}
    stale_sources: list[str] = []
    source_health: dict[str, dict[str, Any]] = {}
    state_sources = state.get("sources") or {}
    for s in schedule.get("sources", []):
        sid = s["id"]
        st_entry = state_sources.get(sid) or {}
        st = st_entry.get("accessibility_status") or s.get("status", "VERIFICATION_REQUIRED")
        source_summary[st] = source_summary.get(st, 0) + 1
        is_stale = bool(st_entry.get("stale", False)) or st in ("TEMPORARILY_UNAVAILABLE", "STALE_DATA", "PARSING_ERROR")
        if is_stale:
            stale_sources.append(sid)
        source_health[sid] = {
            "accessibilityStatus": st,
            "positionImportCapability": st_entry.get("position_import_capability") or s.get("position_import_capability", "UNVERIFIED"),
            "lastCheckedUtc": st_entry.get("last_checked_utc"),
            "lastContentVerifiedIso": st_entry.get("last_content_verified_iso"),
            "consecutiveFailures": int(st_entry.get("consecutive_failures", 0)),
            "stale": is_stale,
        }

        if sid == "sbb_kamuilan" and isinstance(st_entry.get("sbbCoverage"), dict):
            source_health[sid]["listingCoverage"] = st_entry["sbbCoverage"]
            source_health[sid]["lastError"] = st_entry.get("last_error")

    # snapshot içindeki version alanı manifest ile tutarlı olsun (deterministik gzip mtime=0)
    snap_data["snapshotVersion"] = snapshot_version
    snap_data["contentSha256"] = content_sha
    out_snap = dist_dir / f"liyakat_snapshot_v{snapshot_version}.json.gz"
    tmp_snap = out_snap.with_suffix(".tmp")
    raw_snap_bytes = json.dumps(snap_data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(tmp_snap, "wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz_out:
            gz_out.write(raw_snap_bytes)
    tmp_snap.replace(out_snap)

    snap_bytes = out_snap.stat().st_size
    snap_sha = sha256_file(out_snap)
    hist_bytes = effective_hist.stat().st_size if effective_hist.exists() else None
    hist_sha = sha256_file(effective_hist) if effective_hist.exists() else None
    if effective_hist.exists():
        dst_hist = dist_dir / effective_hist.name
        if effective_hist.resolve() != dst_hist.resolve():
            shutil.copy2(effective_hist, dst_hist)

    source_timestamps = _build_source_verification_timestamps(snap_data, state)
    # generatedAtIso: içerik değişmediyse önceki generatedAtIso korunur (sahte tazelik yaratılmaz!)
    freshness_baseline = previous_content_manifest if previous_content_manifest is not None else prev_manifest
    data_changed = (freshness_baseline is None) or (freshness_baseline.get("contentSha256") != content_sha)
    now_iso = datetime.now(timezone.utc).isoformat()
    generated_at_iso = (
        str(snap_data.get("generatedAtIso") or now_iso)
        if data_changed
        else str(freshness_baseline.get("generatedAtIso") or snap_data.get("generatedAtIso") or now_iso)
    )

    manifest: dict[str, Any] = {
        "schemaVersion": 1,
        "repository": repository,
        "snapshotVersion": snapshot_version,
        "generatedAtIso": generated_at_iso,
        "manifestCheckedAtUtc": now_iso,
        "dataChanged": data_changed,
        "contentSha256": content_sha,
        "minSupportedAppVersion": min_app_version,
        "fullSnapshotUrl": f"{base_url.rstrip('/')}/{out_snap.name}",
        "incrementalUpdateUrl": None,
        "snapshotSizeBytes": snap_bytes,
        "snapshotSha256": snap_sha,
        "historicalAssetUrl": f"{base_url.rstrip('/')}/{effective_hist.name}" if effective_hist.exists() else None,
        "historicalVersion": 5 if "v5" in effective_hist.name else (4 if effective_hist.exists() else None),
        "historicalSizeBytes": hist_bytes,
        "historicalSha256": hist_sha,
        "counts": {
            "announcements": len(snap_data.get("announcements", [])),
            "positions": len(snap_data.get("positions", [])),
            "qualificationCodes": len(snap_data.get("qualificationCodes", [])),
            "graduationPrograms": len(snap_data.get("graduationPrograms", [])),
            "nonOsymAnnouncements": sum(1 for a in snap_data.get("announcements", []) if a.get("sourceId") != "osym"),
            "nonOsymPositions": sum(1 for p in snap_data.get("positions", []) if p.get("announcementId") != "osym_kpss_2026_2"),
        },
        "sourceCoverageSummary": source_summary,
        "sourceVerificationTimestamps": source_timestamps,
        "staleOrUnavailableSources": sorted(set(stale_sources)),
        "changeEventSummary": change_events_summary or {},
        "signatureStatus": "UNSIGNED_LOCAL_BUILD_CHECKSUM_ONLY",
        "privacyGuarantee": "PUBLIC_RECRUITMENT_DATA_ONLY_NO_PII",
    }

    if private_key_pem:
        from manifest_verify import sign_manifest_ecdsa_p256
        manifest = sign_manifest_ecdsa_p256(manifest, private_key_pem=private_key_pem, key_id=key_id)

    manifest_path = dist_dir / "manifest.json"
    if manifest_path.exists():
        shutil.copy2(manifest_path, dist_dir / "manifest.previous.json")
    manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2)
    tmp_m = manifest_path.with_suffix(".tmp")
    tmp_m.write_text(manifest_text, encoding="utf-8")
    tmp_m.replace(manifest_path)

    # Sidecar SHA-256 (bütünlük kontrolü; özgünlük kanıtı DEĞİLDİR)
    manifest_sha = sha256_file(manifest_path)
    (dist_dir / "manifest.json.sha256").write_text(f"{manifest_sha}  manifest.json\n", encoding="utf-8")

    # Kalıcı monitor_state kopyası (GitHub Actions runner'lar arası durum aktarımı için)
    if state_path.exists():
        shutil.copy2(state_path, dist_dir / "monitor_state.json")

    health = {
        "status": "SIGNED_ARTIFACT_READY" if private_key_pem else "UNSIGNED_ARTIFACT_READY_NOT_DEPLOYED",
        "repository": repository,
        "snapshotVersion": snapshot_version,
        "dataChanged": data_changed,
        "generatedAtIso": generated_at_iso,
        "manifestCheckedAtUtc": now_iso,
        "sourceCoverageSummary": source_summary,
        "sourceHealth": source_health,
        "staleCount": len(set(stale_sources)),
        "positions": manifest["counts"]["positions"],
        "nonOsymAnnouncements": manifest["counts"]["nonOsymAnnouncements"],
        "nonOsymPositions": manifest["counts"]["nonOsymPositions"],
        "signatureStatus": manifest["signatureStatus"],
        "hostingDeployed": False,
        "stage58": state.get("stage58", {}),
        "collectorBuild": state.get("collectorBuild", {}),
    }
    tmp_h = (dist_dir / "health.json").with_suffix(".tmp")
    tmp_h.write_text(json.dumps(health, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_h.replace(dist_dir / "health.json")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Build dynamic versioned Liyakat snapshot & manifest.")
    parser.add_argument("--snapshot", default=None, help="Path to validated gzip snapshot (default: latest good or baseline).")
    parser.add_argument("--dist-dir", default=str(DIST_DIR))
    parser.add_argument("--state-path", default=str(STATE_PATH))
    parser.add_argument("--base-url", default=os.environ.get("LIYAKAT_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", APPROVED_REPO))
    parser.add_argument("--version", type=int, default=None, help="Optional explicit monotonic version override.")
    parser.add_argument("--private-key-file", default=None)
    parser.add_argument("--private-key-env", default="LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM")
    parser.add_argument("--key-id", default=os.environ.get("LIYAKAT_SIGNING_KEY_ID", "prod-ecdsa-p256-1"))
    parser.add_argument("--require-signing-key", action="store_true", help="Fail safely if production signing key is missing.")
    args = parser.parse_args()

    snap_path: Path
    if args.snapshot:
        snap_path = Path(args.snapshot)
    else:
        latest_good = DATA_DIR / "latest_good_snapshot.json.gz"
        snap_path = latest_good if latest_good.exists() else DEFAULT_SNAPSHOT

    priv_pem: str | None = None
    if args.private_key_file:
        priv_pem = Path(args.private_key_file).read_text(encoding="utf-8")
    elif os.environ.get(args.private_key_env):
        priv_pem = os.environ[args.private_key_env]

    m = build_publication_manifest(
        snapshot_gz=snap_path,
        dist_dir=Path(args.dist_dir),
        base_url=args.base_url,
        snapshot_version=args.version,
        state_path=Path(args.state_path),
        repository=args.repository,
        private_key_pem=priv_pem,
        key_id=args.key_id,
        require_signing_key=args.require_signing_key,
    )
    print(
        f"Published manifest v{m['snapshotVersion']} (dataChanged={m['dataChanged']}): "
        f"{m['snapshotSizeBytes']} bytes sha256={m['snapshotSha256'][:16]}... "
        f"signature={m['signatureStatus']}"
    )


if __name__ == "__main__":
    main()
