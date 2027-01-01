"""Owner-mediated public listing evidence. Never a proxy or an authenticity proof.

The owner fetches only the public SBB website via the existing normal HTTPS adapter.
Only bounded, structured listing fields are transferred, no raw HTML, links, cookies,
credentials, position/eligibility data. Repository write authorization is the trust
boundary; the hash is integrity only, not a signature from SBB.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import os

from .sbb_adapter import (ROOT, SOURCE, TZ, MAX_ROWS, clean, lower, day_month, identity,
                          listing_dates, enforce_sbb_review, is_sbb_listing)

MAX_BYTES = 2*1024*1024
MAX_AGE = timedelta(hours=2)
SCHEMA = "liyakat-sbb-owner-listing-v1"
ROW_KEYS = {"institution", "title", "publication", "publicationDayMonth", "dateLabel", "rows"}


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def iso_utc(value):
    d = datetime.fromisoformat(value)
    if d.utcoffset() != timedelta(0):
        raise ValueError("CAPTURE_TIME_NOT_UTC")
    return d.astimezone(timezone.utc)


def text_field(value, limit, *, empty=False):
    if type(value) is not str or len(value) > limit or value != clean(value) or (not empty and not value):
        raise ValueError("INVALID_LISTING_TEXT")
    if any(ord(c)<32 or ord(c)==127 for c in value) or any(c in value for c in "<>") or "://" in value or "@" in value:
        raise ValueError("UNSAFE_LISTING_TEXT")
    return value


def capture_from_result(result, now):
    cov = result.get("coverage", {})
    if result.get("http_status") != 200 or cov.get("complete") is not True or result.get("positions"):
        raise ValueError("DIRECT_SBB_CAPTURE_INCOMPLETE")
    if type(cov.get("expectedListings")) is not int or cov["expectedListings"] <= 0:
        raise ValueError("EMPTY_CAPTURE_NOT_TRANSFERRED")
    rows = []
    for ann in result["announcements"]:
        if not is_sbb_listing(ann):
            raise ValueError("INVALID_SOURCE_RECORD")
        ev = ann["sbbListingEvidence"]
        rows.append(dict(institution=ann["officialInstitution"], title=ev["title"],
                         publication=ann["originalPublicationDateIso"], publicationDayMonth=ev["publicationDayMonth"],
                         dateLabel=ev["dateLabel"], rows=ev["indistinguishableRows"]))
    rows.sort(key=lambda r: (r["institution"],r["title"],r["publication"],r["dateLabel"]))
    body = dict(schema=SCHEMA, sourceUrl=ROOT, capturedAtUtc=now.astimezone(timezone.utc).isoformat(),
                expectedListings=cov["expectedListings"], listings=rows)
    envelope = dict(payload=body, payloadSha256=digest(body))
    validate_envelope(envelope, now)
    return envelope


def validate_envelope(envelope, now, previous=None, direct_success=None):
    if type(envelope) is not dict or set(envelope) != {"payload","payloadSha256"}:
        raise ValueError("INVALID_ENVELOPE")
    body = envelope["payload"]
    if type(body) is not dict or set(body) != {"schema","sourceUrl","capturedAtUtc","expectedListings","listings"}:
        raise ValueError("INVALID_PAYLOAD")
    if body["schema"] != SCHEMA or body["sourceUrl"] != ROOT or digest(body) != envelope["payloadSha256"]:
        raise ValueError("CAPTURE_INTEGRITY_OR_SOURCE")
    captured = iso_utc(body["capturedAtUtc"])
    now = now.astimezone(timezone.utc)
    if captured > now or now-captured > MAX_AGE:
        raise ValueError("CAPTURE_FUTURE_OR_STALE")
    if direct_success and captured < datetime.fromisoformat(direct_success).astimezone(timezone.utc):
        raise ValueError("CAPTURE_OLDER_THAN_DIRECT_OBSERVATION")
    if previous:
        old = iso_utc(previous["capturedAtUtc"])
        if captured < old or (captured == old and previous["payloadSha256"] != envelope["payloadSha256"]):
            raise ValueError("CAPTURE_REPLAY_OR_CONFLICT")
    rows = body["listings"]
    expected = body["expectedListings"]
    if type(expected) is not int or not 0 < expected <= MAX_ROWS or type(rows) is not list or not 0 < len(rows) <= expected:
        raise ValueError("INVALID_CAPTURE_COUNT")
    records, total = {}, 0
    for row in rows:
        if type(row) is not dict or set(row) != ROW_KEYS:
            raise ValueError("INVALID_ROW_SCHEMA")
        institution = text_field(row["institution"], 300)
        title = text_field(row["title"], 500)
        pub = text_field(row["publication"],10)
        daymonth = text_field(row["publicationDayMonth"],30)
        label = text_field(row["dateLabel"],100,empty=True)
        parts = daymonth.split()
        inferred = day_month(parts[0],parts[1],captured.astimezone(TZ).date(),preceding=True) if len(parts)==2 else None
        if not inferred or inferred.isoformat() != pub:
            raise ValueError("INVALID_PUBLICATION_DATE")
        count = row["rows"]
        if type(count) is not int or not 0 < count <= expected:
            raise ValueError("INVALID_MULTIPLICITY")
        total += count
        aid = SOURCE+"_"+identity(institution,title,pub,label)
        if aid in records:
            raise ValueError("DUPLICATE_GROUP")
        start,end = listing_dates(label,inferred)
        rec = dict(id=aid,campaignId=aid,sourceId=SOURCE,sourceIds=[SOURCE],
                   institutionId=SOURCE+"_"+hashlib.sha256(lower(institution).encode()).hexdigest()[:16],
                   officialInstitution=institution,title=institution+" — "+title,publicationDateIso=pub,
                   originalPublicationDateIso=pub,applicationStartDateIso=start,applicationDeadlineIso=end,
                   firstDiscoveryDateIso=captured.isoformat(),lastVerifiedIso=None,revisionNumber=1,
                   officialAnnouncementUrl=ROOT,sourceReferences=[ROOT],sbbListingOnly=True,
                   sbbListingEvidence=dict(title=title,dateLabel=label,publicationDayMonth=daymonth,
                                           yearInferredFromListingChronology=True,indistinguishableRows=count),
                   sbbEvidenceOrigin="OWNER_CAPTURE_REVIEW_REQUIRED")
        enforce_sbb_review(rec, now.isoformat())
        rec["applicationInstructions"] = "SBB liste bilgisi depo sahibinin yerel yakalamasından geliyor; belge ve başvuru şartları doğrulanmadı. Resmî siteden kontrol edin."
        records[aid]=rec
    if total != expected:
        raise ValueError("CAPTURE_COUNT_MISMATCH")
    return list(records.values()), dict(origin="OWNER_CAPTURE_REVIEW_REQUIRED",
        capturedAtUtc=captured.isoformat(),payloadSha256=envelope["payloadSha256"],expectedListings=expected,
        acceptedRows=total,uniqueListingGroups=len(rows),indistinguishableRows=total-len(rows),
        complete=True, authenticity="REPOSITORY_OWNER_ATTESTATION_NOT_SBB_SIGNATURE")


def load_envelope(path):
    with Path(path).open("rb") as f:
        raw=f.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:
        raise ValueError("CAPTURE_TOO_LARGE")
    return json.loads(raw)

def read_capture(path, now, previous=None, direct_success=None):
    return validate_envelope(load_envelope(path), now, previous, direct_success)

def read_accepted_archive(path, now, previous=None, direct_success=None):
    """Only call on the scope-isolated, locally accepted validation archive.

    Never call on the incoming feed: historical rows are not fresh observations.
    The buffer is bounded; existing signed snapshot rows are retained separately.
    """
    envelope = load_envelope(path)
    captured = iso_utc(envelope["payload"]["capturedAtUtc"])
    age = now.astimezone(timezone.utc) - captured
    if age < timedelta(0) or age > timedelta(days=30):
        raise ValueError("ARCHIVE_OUTSIDE_RETENTION")
    rows, meta = validate_envelope(envelope, captured, previous, direct_success)
    for row in rows:
        enforce_sbb_review(row, now.isoformat())
    meta.update(fresh=False, status="PREVIOUSLY_ACCEPTED_VALIDATION_ARCHIVE",
                complete=False, archiveAgeSeconds=int(age.total_seconds()))
    return rows, meta


def write_capture(path, envelope):
    path=Path(path)
    raw=canonical(envelope)+b"\n"
    if len(raw)>MAX_BYTES:
        raise ValueError("CAPTURE_TOO_LARGE")
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix=".sbb-capture-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(raw)
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


def main():
    parser=argparse.ArgumentParser(description="Capture public SBB listing evidence with owner authorization.")
    parser.add_argument("--output",required=True,type=Path)
    args=parser.parse_args()
    from .live_adapters import run_source_adapter
    result=run_source_adapter(SOURCE)
    now=datetime.now(timezone.utc)
    envelope=capture_from_result(result,now)
    write_capture(args.output,envelope)
    print(json.dumps(dict(status="OWNER_CAPTURE_READY",path=str(args.output),
        capturedAtUtc=envelope["payload"]["capturedAtUtc"],expectedListings=envelope["payload"]["expectedListings"],
        uniqueListingGroups=len(envelope["payload"]["listings"]),payloadSha256=envelope["payloadSha256"]),ensure_ascii=False,indent=2))


if __name__=="__main__":
    try:
        main()
    except (ValueError,OSError,KeyError,TypeError) as exc:
        raise SystemExit("STOP: capture not updated: "+str(exc))
