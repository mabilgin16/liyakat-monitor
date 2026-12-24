#!/usr/bin/env python3
"""
Aşama 5.2: Asimetrik ECDSA P-256 (SHA256withECDSA) Manifest İmzalama ve Doğrulama Aracı.

Özellikler:
- Harici PyPI bağımlılığı gerektirmez (standart sistem `openssl` CLI kullanır).
- Android API 24+ ile yerel olarak uyumlu (java.security.Signature("SHA256withECDSA"), X.509 SPKI Base64/PEM).
- Kanonik (sorted keys, compact UTF-8) JSON yükünü imzalar; `signature` bloğu imzalanan veriden hariç tutulur.
- Depo bağlamını (`mabilgin16/liyakat-monitor`), HTTPS alan adı izin listesini,
  değiştirilemez (immutable) sürüm dosya adını, SHA-256 özetini ve rollback korumasını doğrular.
- SHA-256 tek başına yayıncı özgünlük kanıtı olarak kabul EDİLMEZ.
- Özel anahtar (private key) asla repoya, ZIP'e veya Android APK'sına gömülmez.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

APPROVED_REPOSITORY = "mabilgin16/liyakat-monitor"
ALLOWED_RELEASE_HOSTS = {
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "raw.githubusercontent.com",
}
SIGNATURE_ALGORITHM = "ECDSA_P256_SHA256"
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
IMMUTABLE_SNAPSHOT_RE = re.compile(r"^liyakat_snapshot_v(\d+)\.json\.gz$")


def canonical_manifest_payload_bytes(manifest: dict[str, Any]) -> bytes:
    """`signature` ve `signatureStatus` dışındaki tüm manifest alanlarından deterministik kanonik UTF-8 yükü üretir."""
    payload = {k: v for k, v in manifest.items() if k not in ("signature", "signatureStatus")}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def is_allowed_release_url(url: str, expected_repo: str | None = APPROVED_REPOSITORY) -> bool:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        return False
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_RELEASE_HOSTS:
        return False
    if expected_repo and host == "github.com":
        return parsed.path.lower().startswith(f"/{expected_repo.lower()}/releases/")
    return True


_WINDOWS_OPENSSL_CANDIDATES = (
    r"C:\Program Files\Git\usr\bin\openssl.exe",
    r"C:\Program Files\Git\mingw64\bin\openssl.exe",
    r"C:\Program Files (x86)\Git\usr\bin\openssl.exe",
    r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe",
)


class OpenSSLNotFoundError(RuntimeError):
    """OpenSSL CLI binary could not be located on PATH or standard Windows install paths."""


def find_openssl_executable() -> str | None:
    """Locate `openssl` on PATH or common Git for Windows / OpenSSL installation directories."""
    found = shutil.which("openssl")
    if found:
        return found
    for candidate in _WINDOWS_OPENSSL_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def _missing_openssl_message() -> str:
    return (
        "OpenSSL executable not found. ECDSA P-256 signature verification requires OpenSSL. "
        "On Windows, install Git for Windows (includes openssl.exe) and add it to PATH in PowerShell: "
        '$env:PATH = "C:\\Program Files\\Git\\usr\\bin;$env:PATH" '
        "or install OpenSSL via winget (e.g. winget install ShiningLight.OpenSSL.Light)."
    )


def _run_openssl(args: list[str], input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    openssl_bin = find_openssl_executable()
    if not openssl_bin:
        raise OpenSSLNotFoundError(_missing_openssl_message())
    try:
        return subprocess.run(
            [openssl_bin, *args],
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except FileNotFoundError as exc:
        raise OpenSSLNotFoundError(_missing_openssl_message()) from exc


def sign_manifest_ecdsa_p256(
    manifest: dict[str, Any],
    private_key_pem: str,
    key_id: str = "prod-ecdsa-p256-1",
) -> dict[str, Any]:
    """Kanonik manifest yükünü ECDSA P-256 (SHA-256, DER Base64) ile imzalar."""
    payload_bytes = canonical_manifest_payload_bytes(manifest)
    payload_sha = sha256_bytes(payload_bytes)
    key_fd, key_path = tempfile.mkstemp(prefix="liyakat_key_", suffix=".pem")
    try:
        os.chmod(key_path, 0o600)
        with os.fdopen(key_fd, "w", encoding="utf-8") as kf:
            kf.write(private_key_pem)
        proc = _run_openssl(
            ["dgst", "-sha256", "-sign", key_path],
            input_bytes=payload_bytes,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"OpenSSL ECDSA signing failed: {proc.stderr.decode('utf-8', 'replace')[:200]}")
        sig_b64 = base64.b64encode(proc.stdout).decode("ascii")
    finally:
        try:
            os.unlink(key_path)
        except OSError:
            pass

    signed = dict(manifest)
    signed["signatureStatus"] = "ECDSA_P256_SIGNED"
    signed["signature"] = {
        "algorithm": SIGNATURE_ALGORITHM,
        "keyId": key_id,
        "signedPayloadSha256": payload_sha,
        "valueBase64": sig_b64,
    }
    return signed


def verify_manifest_signature_ecdsa_p256(
    manifest: dict[str, Any],
    public_key_pem: str,
) -> tuple[bool, list[str]]:
    """Manifest üzerindeki ECDSA P-256 imzasını yalnızca açık anahtarla doğrular."""
    errors: list[str] = []
    sig_obj = manifest.get("signature")
    if not isinstance(sig_obj, dict):
        return False, ["Manifest digital signature block is missing (SHA-256 alone does not prove authenticity)"]
    if sig_obj.get("algorithm") != SIGNATURE_ALGORITHM:
        return False, [f"Unsupported signature algorithm: {sig_obj.get('algorithm')}"]
    sig_b64 = sig_obj.get("valueBase64")
    if not isinstance(sig_b64, str) or not sig_b64:
        return False, ["Signature valueBase64 missing"]
    try:
        sig_bytes = base64.b64decode(sig_b64, validate=True)
    except Exception:
        return False, ["Signature valueBase64 is not valid Base64"]

    payload_bytes = canonical_manifest_payload_bytes(manifest)
    payload_sha = sha256_bytes(payload_bytes)
    declared_sha = sig_obj.get("signedPayloadSha256")
    if declared_sha != payload_sha:
        errors.append(f"Signed payload digest mismatch: declared={declared_sha} actual={payload_sha}")
        return False, errors

    pub_fd, pub_path = tempfile.mkstemp(prefix="liyakat_pub_", suffix=".pem")
    sig_fd, sig_path = tempfile.mkstemp(prefix="liyakat_sig_", suffix=".der")
    try:
        with os.fdopen(pub_fd, "w", encoding="utf-8") as pf:
            pf.write(public_key_pem)
        with os.fdopen(sig_fd, "wb") as sf:
            sf.write(sig_bytes)
        try:
            proc = _run_openssl(
                ["dgst", "-sha256", "-verify", pub_path, "-signature", sig_path],
                input_bytes=payload_bytes,
            )
        except OpenSSLNotFoundError as exc:
            errors.append(str(exc))
            return False, errors
        if proc.returncode != 0:
            errors.append(f"ECDSA signature verification failed: {proc.stderr.decode('utf-8', 'replace')[:160]}")
            return False, errors
    finally:
        for p in (pub_path, sig_path):
            try:
                os.unlink(p)
            except OSError:
                pass
    return True, []


def verify_manifest_file(
    manifest_path: Path,
    dist_dir: Path | None = None,
    public_key_pem: str | None = None,
    require_signature: bool = False,
    expected_repo: str = APPROVED_REPOSITORY,
    min_version: int = 1,
    require_files: bool = False,
) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not manifest_path.exists():
        return False, [f"Manifest not found: {manifest_path}"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, [f"Invalid manifest JSON: {exc}"]

    if manifest.get("schemaVersion") != 1:
        errors.append(f"Unsupported schemaVersion: {manifest.get('schemaVersion')}")

    ver = manifest.get("snapshotVersion")
    if not isinstance(ver, int) or ver < min_version:
        errors.append(f"Invalid or rollback snapshotVersion: {ver} < {min_version}")

    repo = manifest.get("repository")
    if expected_repo and repo != expected_repo:
        errors.append(f"Unexpected repository binding: {repo!r} != {expected_repo!r}")

    snap_sha = str(manifest.get("snapshotSha256", "")).lower()
    if not HEX64_RE.match(snap_sha):
        errors.append("Missing or invalid snapshotSha256")

    snap_url = str(manifest.get("fullSnapshotUrl", ""))
    if not is_allowed_release_url(snap_url, expected_repo=expected_repo):
        errors.append(f"Disallowed or non-HTTPS fullSnapshotUrl: {snap_url}")
    else:
        fname = urlparse(snap_url).path.rsplit("/", 1)[-1]
        m = IMMUTABLE_SNAPSHOT_RE.match(fname)
        if not m or int(m.group(1)) != ver:
            errors.append(f"Snapshot asset must be immutable versioned filename liyakat_snapshot_v{ver}.json.gz, got {fname!r}")

    if manifest.get("privacyGuarantee") != "PUBLIC_RECRUITMENT_DATA_ONLY_NO_PII":
        errors.append("privacyGuarantee marker missing or invalid")

    # Sidecar SHA-256 (integrity check only — NOT authenticity!)
    sidecar = manifest_path.parent / "manifest.json.sha256"
    if sidecar.exists():
        recorded = sidecar.read_text(encoding="utf-8").strip().split()[0].lower()
        actual = sha256_file(manifest_path)
        if recorded != actual:
            errors.append(f"Manifest sidecar SHA-256 mismatch: expected {recorded}, got {actual}")

    # Local artifact hash check (require_files=True rejects missing required files!)
    base_dir = dist_dir or manifest_path.parent
    if isinstance(ver, int) and ver >= 1:
        snap_file = base_dir / f"liyakat_snapshot_v{ver}.json.gz"
        if snap_file.exists():
            actual_snap_sha = sha256_file(snap_file)
            if actual_snap_sha != snap_sha:
                errors.append(f"Snapshot SHA-256 mismatch: manifest={snap_sha} actual={actual_snap_sha}")
            actual_size = snap_file.stat().st_size
            if manifest.get("snapshotSizeBytes") != actual_size:
                errors.append(f"Snapshot size mismatch: manifest={manifest.get('snapshotSizeBytes')} actual={actual_size}")
        elif require_files:
            errors.append(f"Required snapshot file missing: {snap_file.name}")

    # Historical archive integrity check (when listed & present or required in dist_dir)
    hist_url = manifest.get("historicalAssetUrl")
    hist_sha = str(manifest.get("historicalSha256") or "").lower()
    if hist_url:
        if not is_allowed_release_url(str(hist_url), expected_repo=expected_repo):
            errors.append(f"Disallowed or non-HTTPS historicalAssetUrl: {hist_url}")
        if not HEX64_RE.match(hist_sha):
            errors.append("Missing or invalid historicalSha256")
        else:
            hist_fname = urlparse(str(hist_url)).path.rsplit("/", 1)[-1]
            hist_file = base_dir / hist_fname
            if hist_file.exists():
                actual_hist_sha = sha256_file(hist_file)
                if actual_hist_sha != hist_sha:
                    errors.append(f"Historical archive SHA-256 mismatch: manifest={hist_sha} actual={actual_hist_sha}")
                actual_hist_size = hist_file.stat().st_size
                if manifest.get("historicalSizeBytes") is not None and manifest.get("historicalSizeBytes") != actual_hist_size:
                    errors.append(f"Historical archive size mismatch: manifest={manifest.get('historicalSizeBytes')} actual={actual_hist_size}")
            elif require_files:
                errors.append(f"Required historical archive file missing: {hist_fname}")

    # Asymmetric authenticity check
    if public_key_pem:
        ok, sig_errs = verify_manifest_signature_ecdsa_p256(manifest, public_key_pem)
        if not ok:
            errors.extend(sig_errs)
    elif require_signature:
        errors.append("Public verification key required because --require-signature is enabled")
    elif manifest.get("signature"):
        errors.append("Manifest contains a digital signature block but no public key was provided to verify it")

    return (len(errors) == 0), errors


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify Liyakat manifest integrity and ECDSA P-256 authenticity.")
    parser.add_argument("--manifest", default="collector/data/dist/manifest.json")
    parser.add_argument("--dist-dir", default=None)
    parser.add_argument("--public-key-file", default=None)
    parser.add_argument("--public-key-env", default="LIYAKAT_MANIFEST_PUBLIC_KEY_PEM")
    parser.add_argument("--require-signature", action="store_true")
    parser.add_argument("--allow-missing-files", action="store_true", help="Only validate manifest metadata without requiring artifact files on disk.")
    parser.add_argument("--expected-repo", default=APPROVED_REPOSITORY)
    parser.add_argument("--min-version", type=int, default=1)
    args = parser.parse_args()

    pub_pem: str | None = None
    if args.public_key_file:
        pub_pem = Path(args.public_key_file).read_text(encoding="utf-8")
    elif os.environ.get(args.public_key_env):
        pub_pem = os.environ[args.public_key_env]

    manifest_path = Path(args.manifest)
    dist_dir = Path(args.dist_dir) if args.dist_dir else manifest_path.parent
    ok, errs = verify_manifest_file(
        manifest_path=manifest_path,
        dist_dir=dist_dir,
        public_key_pem=pub_pem,
        require_signature=args.require_signature,
        expected_repo=args.expected_repo,
        min_version=args.min_version,
        require_files=not args.allow_missing_files,
    )
    if not ok:
        print(json.dumps({"ok": False, "errors": errs}, ensure_ascii=False, indent=2), file=sys.stderr)
        sys.exit(1)

    auth_mode = "ECDSA_P256_VERIFIED" if pub_pem else "CHECKSUM_ONLY_NOT_AUTHENTICITY"
    print(json.dumps({"ok": True, "manifest": str(manifest_path), "authenticityMode": auth_mode}, ensure_ascii=False))


if __name__ == "__main__":
    main()
