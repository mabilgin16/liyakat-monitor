"""Stage 6.1: fail-closed release allocation and immutable production publication."""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from manifest_verify import verify_manifest_file
from publish_snapshot import build_publication_manifest, canonical_content_sha256, sha256_file

REPO = "mabilgin16/liyakat-monitor"
MIN_VERSION = 23
HIST = "liyakat_historical_v5.json.gzbin"
HIST_SHA = "405f138da326c593435c0d73875c252617860f1f7261d4b5bf825de48795b803"
TAG = re.compile(r"snapshot-v([1-9][0-9]*)\Z")
PUBLIC_KEY = "LIYAKAT_MANIFEST_PUBLIC_KEY_PEM"
PRIVATE_KEY = "LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    tmp = path.with_name(path.name + ".stage61.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def copy_atomic(src, dst):
    tmp = dst.with_name(dst.name + ".stage61.tmp")
    shutil.copyfile(src, tmp)
    tmp.replace(dst)


def snapshot(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def tag_version(tag):
    m = TAG.fullmatch(tag)
    if not m:
        raise ValueError("Unexpected release tag")
    return int(m[1])


def version(value):
    if type(value) is not int or value < 1:
        raise ValueError("Invalid snapshot version")
    return value


def snap_name(v):
    return f"liyakat_snapshot_v{version(v)}.json.gz"


def approved_scope(scope):
    if scope not in ("production", "validation"):
        raise ValueError("Unknown publication scope")
    if scope == "production" and (os.environ.get("GITHUB_REF") != "refs/heads/main" or
                                     os.environ.get("GITHUB_REPOSITORY") != REPO):
        raise ValueError("Production requires approved repository main")


def command(*args):
    # Never include stderr or credentials in exceptions/logs.
    p = subprocess.run(args, capture_output=True, text=True, timeout=180)
    if p.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed (exit {p.returncode})")
    return p.stdout


def highest_tag():
    result = command("git", "ls-remote", "--tags", "--refs",
                     f"https://github.com/{REPO}.git")
    versions = []
    for line in result.splitlines():
        sha, sep, ref = line.partition("\t")
        if not sep or not re.fullmatch(r"[a-f0-9]{40}", sha) or not ref.startswith("refs/tags/"):
            raise ValueError("Malformed remote tag response")
        name = ref.removeprefix("refs/tags/")
        if TAG.fullmatch(name):
            versions.append(tag_version(name))
    if not versions:
        raise ValueError("No production version tags found")
    return max(versions)


def check_bundle(folder, public_key, signed=True, min_version=1):
    path = folder / "manifest.json"
    m = read_json(path)
    v = version(m.get("snapshotVersion"))
    if not (folder / "manifest.json.sha256").is_file():
        raise ValueError("Required manifest sidecar missing")
    if signed and not public_key:
        raise ValueError("Production public verification key missing")
    if not signed and (m.get("signature") or m.get("signatureStatus") != "UNSIGNED_LOCAL_BUILD_CHECKSUM_ONLY"):
        raise ValueError("Validation artifact must be unsigned")
    ok, errors = verify_manifest_file(path, folder, public_key if signed else None,
                                     require_signature=signed, expected_repo=REPO,
                                     min_version=min_version, require_files=True)
    if not ok:
        raise ValueError("Invalid artifact: " + "; ".join(errors))
    if signed and m.get("signatureStatus") != "ECDSA_P256_SIGNED":
        raise ValueError("Unexpected signature status")
    if (m.get("historicalVersion") != 5 or m.get("historicalSha256") != HIST_SHA
            or not str(m.get("historicalAssetUrl", "")).endswith("/" + HIST)
            or not (folder / HIST).is_file() or sha256_file(folder / HIST) != HIST_SHA):
        raise ValueError("Historical v5 archive integrity violation")
    data = snapshot(folder / snap_name(v))
    if (data.get("schemaVersion") != 1 or version(data.get("snapshotVersion")) != v
            or canonical_content_sha256(data) != m.get("contentSha256")
            or data.get("contentSha256") != m.get("contentSha256")):
        raise ValueError("Snapshot/manifest version or canonical content conflict")
    return m


def remote_baseline(folder, public_key):
    if not public_key:
        raise ValueError("Production public verification key missing")
    latest = json.loads(command("gh", "release", "view", "--repo", REPO,
                                "--json", "tagName,isDraft,isPrerelease"))
    if latest.get("isDraft") or latest.get("isPrerelease"):
        raise ValueError("Latest release is not production")
    tag = latest["tagName"]
    v = tag_version(tag)
    high = highest_tag()
    if high < v:
        raise ValueError("Remote tag listing contradicts latest")
    folder.mkdir(parents=True, exist_ok=False)
    names = ["manifest.json", "manifest.json.sha256", snap_name(v), HIST, "monitor_state.json"]
    flags = [arg for n in names for arg in ("--pattern", n)]
    command("gh", "release", "download", tag, "--repo", REPO, "--dir", str(folder), *flags)
    m = check_bundle(folder, public_key)
    if m["snapshotVersion"] != v:
        raise ValueError("Latest tag/manifest mismatch")
    return {"version": v, "highestTag": high, "manifestSha256": sha256_file(folder / "manifest.json"),
            "contentSha256": m["contentSha256"], "snapshotSha256": m["snapshotSha256"]}


def state_matches(state, m):
    return (type(state.get("last_good_snapshot_version")) is int
            and state["last_good_snapshot_version"] == m["snapshotVersion"]
            and state.get("last_content_sha256") == m["contentSha256"]
            and isinstance(state.get("sources"), dict))


def prepare(data, scope, public_key):
    approved_scope(scope)
    previous = data / "stage61_previous"
    if previous.exists():
        raise ValueError("Unexpected pre-existing baseline directory")
    remote = remote_baseline(previous, public_key)
    m = read_json(previous / "manifest.json")
    state_path = data / "monitor_state.json"
    snap_path = data / "latest_good_snapshot.json.gz"
    # Only byte-identical signed production snapshot permits cache state reuse.
    # Unpublished/failed/validation state is never a production baseline.
    valid_cache = False
    try:
        cached = read_json(state_path)
        raw_sha = sha256_file(snap_path)
        valid_cache = (cached.get("stage61Scope") == scope and state_matches(cached, m)
                       and raw_sha == m["snapshotSha256"])
        if scope == "validation" and cached.get("stage61Scope") == "validation":
            cached_snapshot = snapshot(snap_path)
            valid_cache = (cached.get("stage61BaselineManifestSha256") == remote["manifestSha256"]
                           and cached.get("stage61CandidateSha256") == raw_sha
                           and cached_snapshot.get("schemaVersion") == 1
                           and version(cached_snapshot.get("snapshotVersion")) >= remote["version"]
                           and state_matches(cached, {"snapshotVersion": cached_snapshot["snapshotVersion"],
                               "contentSha256": canonical_content_sha256(cached_snapshot)}))
    except (OSError, ValueError, TypeError, AttributeError, EOFError):
        pass
    if not valid_cache:
        released_state = read_json(previous / "monitor_state.json")
        # State is operational metadata, not part of the signed content. Discard an inconsistent one.
        state = released_state if state_matches(released_state, m) else {"sources": {}}
        state.update(last_good_snapshot_version=m["snapshotVersion"], last_content_sha256=m["contentSha256"])
        state["stage61Scope"] = scope
        write_json(state_path, state)
        copy_atomic(previous / snap_name(m["snapshotVersion"]), snap_path)
    write_json(data / "stage61_baseline.json", {**remote, "scope": scope})
    return remote


def plan_version(previous, highest, candidate_hash, scope, candidate_version=None):
    v = version(previous["snapshotVersion"])
    high = version(highest)
    if high < v:
        raise ValueError("Remote version regression")
    # Validation is never signed and never reuses a production version.
    if scope == "production" and v >= MIN_VERSION and high == v and candidate_hash == previous["contentSha256"]:
        return v, False
    floor = max(MIN_VERSION, high + 1, v + 1)
    if scope == "validation" and candidate_version is not None:
        floor = max(floor, version(candidate_version))
    return floor, True


def build(data, scope, public_key, private_key=None, key_id="prod-ecdsa-p256-1"):
    approved_scope(scope)
    if scope == "production" and not private_key:
        raise ValueError("Production signing key required")
    if scope == "validation" and private_key:
        raise ValueError("Signing key must not reach validation")
    baseline = read_json(data / "stage61_baseline.json")
    previous = data / "stage61_previous"
    prev = check_bundle(previous, public_key)
    if (baseline["scope"] != scope or baseline["version"] != prev["snapshotVersion"]
            or baseline["manifestSha256"] != sha256_file(previous / "manifest.json")):
        raise ValueError("Baseline changed after prepare")
    state_path = data / "monitor_state.json"
    snap_path = data / "latest_good_snapshot.json.gz"
    summary_path = data / "last_run_summary.json"
    summary = read_json(summary_path)
    if summary.get("status") not in ("COLLECTED_UPDATED", "COLLECTED_UNCHANGED"):
        raise ValueError("Collector did not produce a validated snapshot; quarantine preserved")
    candidate = snapshot(snap_path)
    sha = canonical_content_sha256(candidate)
    state = read_json(state_path)
    if (candidate.get("schemaVersion") != 1 or version(candidate.get("snapshotVersion")) < baseline["version"]
            or state.get("stage61Scope") != scope
            or state.get("last_good_snapshot_version") != candidate["snapshotVersion"]
            or state.get("last_content_sha256") != sha or summary.get("content_sha256") != sha
            or summary.get("snapshot_version") != candidate["snapshotVersion"]):
        raise ValueError("Collector snapshot/state/summary mismatch")
    v, create = plan_version(prev, baseline["highestTag"], sha, scope, candidate["snapshotVersion"])
    dist = data / "dist"
    if dist.exists():
        raise ValueError("Dist must be fresh; existing artifacts are never overwritten")
    dist.mkdir()
    # Produce clean, version-pinned assets. For unchanged production, retain EXACT released bytes.
    # Health is informational and separately generated even when release objects are reused.
    source = snap_path if create else previous / snap_name(v)
    m = build_publication_manifest(snapshot_gz=source, hist_gz=previous / HIST,
            dist_dir=dist, base_url=f"https://github.com/{REPO}/releases/download/snapshot-v{v}",
            snapshot_version=v, state_path=state_path, repository=REPO,
            private_key_pem=private_key if scope == "production" and create else None,
            key_id=key_id, require_signing_key=scope == "production" and create,
            change_events_summary=summary.get("change_event_summary", {}),
            previous_content_manifest=prev)
    if not create:
        for name in ("manifest.json", "manifest.json.sha256", snap_name(v), HIST):
            shutil.copyfile(previous / name, dist / name)
        m = prev
    checked = check_bundle(dist, public_key, signed=scope == "production", min_version=MIN_VERSION)
    if checked["snapshotVersion"] != v or checked["contentSha256"] != sha:
        raise ValueError("Built snapshot conflicts with plan")
    # Persist exactly the published candidate bytes, not the collector's provisional version.
    state.update(last_good_snapshot_version=v, last_content_sha256=sha, stage61Scope=scope,
                 stage61BaselineManifestSha256=baseline["manifestSha256"],
                 stage61CandidateSha256=m["snapshotSha256"])
    write_json(state_path, state)
    copy_atomic(dist / snap_name(v), snap_path)
    shutil.copyfile(state_path, dist / "monitor_state.json")
    health = read_json(dist / "health.json")
    health.update(snapshotVersion=v, dataChanged=sha != prev["contentSha256"],
                  generatedAtIso=m["generatedAtIso"], signatureStatus=m["signatureStatus"],
                  status="SIGNED_ARTIFACT_READY" if scope == "production" else "UNSIGNED_ARTIFACT_READY_NOT_DEPLOYED",
                  publicationScope=scope, releaseGuardStage="6.1", releaseCreated=False)
    write_json(dist / "health.json", health)
    plan = {**baseline, "nextVersion": v, "createRelease": create and scope == "production",
            "manifestSha256New": sha256_file(dist / "manifest.json"),
            "snapshotSha256New": m["snapshotSha256"], "commit": os.environ.get("GITHUB_SHA", "")}
    write_json(dist / "release_plan.json", plan)
    summary.update(collected_snapshot_version=summary["snapshot_version"], snapshot_version=v,
                   release_guard=plan)
    write_json(summary_path, summary)
    return plan


def publish(dist, public_key):
    approved_scope("production")
    plan = read_json(dist / "release_plan.json")
    commit = os.environ.get("GITHUB_SHA", "")
    if (plan.get("scope") != "production" or not re.fullmatch("[a-f0-9]{40}", commit)
            or plan.get("commit") != commit):
        raise ValueError("Unapproved artifact scope/commit")
    m = check_bundle(dist, public_key, min_version=MIN_VERSION)
    v = version(m["snapshotVersion"])
    if (v != plan["nextVersion"] or sha256_file(dist / "manifest.json") != plan["manifestSha256New"]
            or m["snapshotSha256"] != plan["snapshotSha256New"]):
        raise ValueError("Publication artifact changed")
    with tempfile.TemporaryDirectory() as temp:
        prev_dir = Path(temp) / "baseline"
        current = remote_baseline(prev_dir, public_key)
        if any(plan.get(k) != val for k, val in current.items()):
            raise ValueError("Production release or tag floor changed; rerun collection")
        prev = read_json(prev_dir / "manifest.json")
        expected, create = plan_version(prev, current["highestTag"], m["contentSha256"], "production")
        if v != expected or plan.get("createRelease") is not create:
            raise ValueError("Release allocation conflict")
        if not create:
            for name in ("manifest.json", "manifest.json.sha256", snap_name(v), HIST):
                if sha256_file(dist / name) != sha256_file(prev_dir / name):
                    raise ValueError("Immutable version bytes differ")
            return "UNCHANGED_NO_RELEASE_WRITE"
        base = f"https://github.com/{REPO}/releases/download/snapshot-v{v}"
        if m["fullSnapshotUrl"] != f"{base}/{snap_name(v)}" or m["historicalAssetUrl"] != f"{base}/{HIST}":
            raise ValueError("New release assets must reference immutable tag")
        state = read_json(dist / "monitor_state.json")
        if not state_matches(state, m) or state.get("stage61Scope") != "production":
            raise ValueError("Invalid release state")
        tag = f"snapshot-v{v}"
        names = [snap_name(v), "manifest.json", "manifest.json.sha256", HIST, "health.json", "monitor_state.json"]
        if any(not (dist / name).is_file() for name in names):
            raise ValueError("Missing release assets")
        # Atomically reserve a NEW tag. A race/existing tag fails, never edits any release.
        command("gh", "api", "--method", "POST", f"repos/{REPO}/git/refs",
                "-f", f"ref=refs/tags/{tag}", "-f", f"sha={commit}")
        command("gh", "release", "create", tag, *(str(dist / name) for name in names),
                "--repo", REPO, "--verify-tag", "--title", f"Liyakat Snapshot v{v}",
                "--notes", f"Verified public recruitment snapshot v{v}.", "--latest")
        return f"CREATED_{tag}"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=("prepare", "build", "publish"))
    p.add_argument("--data-dir", type=Path, default=Path("collector/data"))
    p.add_argument("--dist-dir", type=Path)
    p.add_argument("--scope", choices=("production", "validation"), default="validation")
    p.add_argument("--require-signing-key", action="store_true")
    a = p.parse_args()
    key = os.environ.get(PUBLIC_KEY)
    if a.action == "prepare":
        result = prepare(a.data_dir, a.scope, key)
    elif a.action == "build":
        if a.scope == "production" and not a.require_signing_key:
            raise ValueError("Production requires explicit signing gate")
        result = build(a.data_dir, a.scope, key, os.environ.get(PRIVATE_KEY),
                       os.environ.get("LIYAKAT_SIGNING_KEY_ID", "prod-ecdsa-p256-1"))
    else:
        result = publish(a.dist_dir or a.data_dir / "dist", key)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
