"""SBB public timeline listing adapter. No session scraping or access-control bypass."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
import hashlib
import json
import re
from urllib.parse import urljoin, urlsplit, parse_qs

ROOT = "https://kamuilan.sbb.gov.tr/"
SOURCE = "sbb_kamuilan"
TZ = timezone(timedelta(hours=3))
MAX_ROWS = 2000
MONTHS = dict(zip("ocak şubat mart nisan mayıs haziran temmuz ağustos eylül ekim kasım aralık".split(), range(1, 13)))
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
NOTE = "SBB resmî ilan listesinde yer alıyor. İlanın belgesi ve başvuru şartları henüz doğrulanmadı. Resmî listede kurum ve başlıkla arayın."


def clean(s):
    return " ".join(s.split())


def lower(s):
    return clean(s).replace("İ", "i").replace("I", "ı").lower()


def trusted_root(url):
    try:
        p = urlsplit(url or "")
        return p.scheme == "https" and p.netloc == "kamuilan.sbb.gov.tr" and p.path in ("", "/") and not p.query and not p.fragment
    except ValueError:
        return False


def detail_link(href):
    try:
        p = urlsplit(urljoin(ROOT, href or ""))
        q = parse_qs(p.query, strict_parsing=True)
        return (p.scheme == "https" and p.netloc == "kamuilan.sbb.gov.tr"
                and p.path.lower() == "/ilandetay.aspx" and not p.fragment
                and set(q) == {"kod"} and len(q["kod"]) == 1
                and bool(re.fullmatch(r"[A-Za-z0-9+/=]{8,512}", q["kod"][0])))
    except (ValueError, TypeError):
        return False


class Timeline(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.header = []
        self.count = []
        self.nav_count = 0
        self.group = None
        self.row = None
        self.rows = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        ids = [x[1].get("id") for x in self.stack]
        if tag == "ul" and a.get("id") == "nav2" and "ContentColumn" in ids:
            self.nav_count += 1
        if "nav2" in ids:
            if tag == "li":
                self.group = {"day": [], "month": []}
            elif tag == "a":
                self.row = {"href": a.get("href"), "institution": [], "title": [], "dates": [],
                            "day": clean("".join((self.group or {}).get("day", []))),
                            "month": clean("".join((self.group or {}).get("month", [])))}
        if tag not in VOID:
            self.stack.append((tag, a))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        ids = [x[1].get("id") for x in self.stack]
        tags = [x[0] for x in self.stack]
        classes = {c for _, a in self.stack for c in (a.get("class") or "").split()}
        if "ContentColumn" in ids:
            if "lb_header" in ids:
                self.header.append(data)
            if "lb_ilansayi" in ids:
                self.count.append(data)
            if "nav2" in ids and self.group is not None and "time" in tags:
                if "h4" in tags:
                    self.group["day"].append(data)
                if "h3" in tags:
                    self.group["month"].append(data)
            if "nav2" in ids and self.row is not None:
                if "alt_p1" in classes:
                    self.row["institution"].append(data)
                if "alt_p2" in classes:
                    self.row["dates" if "em" in tags else "title"].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        if tag == "li":
            self.group = None
        for i in range(len(self.stack)-1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def day_month(day, month, anchor, preceding=False):
    try:
        day, month = int(day), MONTHS[lower(month)]
    except (ValueError, KeyError):
        return None
    options = []
    for year in (anchor.year-1, anchor.year, anchor.year+1):
        try:
            value = date(year, month, day)
            if not preceding or value <= anchor:
                options.append(value)
        except ValueError:
            pass
    if not options:
        return None
    candidate = min(options, key=lambda value: abs((value-anchor).days))
    return candidate if abs((candidate-anchor).days) <= 180 else None


def listing_dates(raw, pub):
    if not pub:
        return None, None
    m = re.fullmatch(r"\s*\(\s*(\d{1,2})\s+([^\W\d_]+)\s*[-–]\s*(\d{1,2})\s+([^\W\d_]+)\s*\)\s*", raw, re.UNICODE)
    if not m:
        return None, None
    start = day_month(m[1], m[2], pub)
    end = day_month(m[3], m[4], start) if start else None
    if not start or not end or end < start:
        return None, None
    return start.isoformat(), end.isoformat()


def identity(institution, title, publication, date_label):
    # Opaque 'kod' is randomized every page load. Identical visible rows are
    # not provably distinct campaigns; keep a multiplicity count, never sum quota.
    data = json.dumps([lower(institution), lower(title), publication, lower(date_label)], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()[:24]


def is_sbb_listing(ann):
    ev = ann.get("sbbListingEvidence")
    return (ann.get("sourceId") == SOURCE and isinstance(ev, dict)
            and ann.get("sbbListingOnly") is True and ann.get("officialAnnouncementUrl") == ROOT
            and ann.get("id") == SOURCE+"_"+identity(ann.get("officialInstitution") or "", ev.get("title") or "",
                                                       ann.get("originalPublicationDateIso"), ev.get("dateLabel") or ""))


def categories(title):
    s = lower(title)
    if re.search(r"öğretim|akademik|araştırma görevlisi", s):
        return "AKADEMIK_DIGER", "UNKNOWN"
    if re.search(r"sürekli\s+işçi", s):
        return "SUREKLI_ISCI", "PUBLIC_PERMANENT_WORKER"
    if re.search(r"sözleşmeli", s):
        return "SOZLESMELI_PERSONEL", "CONTRACTED_PUBLIC_PERSONNEL"
    if re.search(r"\bmemur\b", s):
        return "MEMUR_ALIMI", "CIVIL_SERVANT"
    return "AKADEMIK_DIGER", "UNKNOWN"


def enforce_sbb_review(ann, now_iso):
    if not is_sbb_listing(ann):
        return
    from .universal_classifier import classify_record
    ev = ann["sbbListingEvidence"]
    title = ev["title"]
    category, employment = categories(title)
    cls = classify_record(title=title, institution=ann["officialInstitution"], source_id=SOURCE,
                          url=ROOT, app_start=ann.get("applicationStartDateIso"),
                          app_end=ann.get("applicationDeadlineIso"), now_iso=now_iso)
    semantic_event = cls["announcementEvent"]
    # A plain listing may be a recruitment or an ambiguous notice. Never
    # auto-promote results, corrections or cancellations to new opportunities.
    if semantic_event in {"GENERAL_INFORMATION", "UNRELATED_NEWS", "UNKNOWN"}:
        semantic_event = "ORIGINAL_RECRUITMENT" if re.search(r"alacak|alım|alınacak", lower(title)) else "UNKNOWN"
    if semantic_event == "ORIGINAL_RECRUITMENT":
        event_type, uc = "NEW_RECRUITMENT", "NEW_PUBLIC_RECRUITMENT"
    else:
        event_type, uc = cls["announcementType"], cls["universalCategory"]
        if event_type == "NEW_RECRUITMENT":
            event_type, uc = "CORRECTION_NOTICE", "RECRUITMENT_AMENDMENT"
    cancelled = bool(re.search(r"\biptal\b", lower(title)))
    today = datetime.fromisoformat(now_iso).astimezone(TZ).date().isoformat()
    closed = bool(ann.get("applicationDeadlineIso") and ann["applicationDeadlineIso"] < today)
    if cancelled:
        semantic_event, event_type, uc = "AMENDMENT", "CORRECTION_NOTICE", "RECRUITMENT_CANCELLATION"
    ann.update(category=category, employmentType=employment, recruitmentMethod="UNKNOWN",
               announcementType="APPLICATION_CLOSED" if closed and semantic_event == "ORIGINAL_RECRUITMENT" else event_type,
               announcementEvent=semantic_event, campaignState="REVIEW_REQUIRED",
               universalCategory=uc, triageDisposition="REVIEW_POTENTIAL_RECRUITMENT" if semantic_event == "ORIGINAL_RECRUITMENT" else "REVIEW_UNLINKED_FOLLOW_UP",
               lifecycleState="CLOSED" if closed else "DATE_UNKNOWN", listingKind="RECRUITMENT" if semantic_event=="ORIGINAL_RECRUITMENT" else "PROCESS_NOTICE",
               verificationStatus="REVIEW_REQUIRED", notifyPolicy="NONE", totalQuota=None,
               deadlineTimeVerified=False, officialApplicationUrl=None, originalDocumentUrl=None,
               isCancelled=cancelled, isTestData=False, kpssStatus="UNKNOWN",
               applicationInstructions=("SBB liste bilgisi depo sahibinin yerel yakalamasından geliyor; belge ve başvuru şartları doğrulanmadı. Resmî siteden kontrol edin." if ann.get("sbbEvidenceOrigin") == "OWNER_CAPTURE_REVIEW_REQUIRED" else NOTE), quarantineReason="SBB_LISTING_ONLY_DETAIL_NOT_VERIFIED")


def parse_sbb_listing(html, now=None):
    now = now or datetime.now(TZ)
    now_iso = now.isoformat()
    today = now.astimezone(TZ).date()
    p = Timeline()
    p.feed(html)
    p.close()
    count = re.fullmatch(r"(\d{1,5})\s+ilan", lower("".join(p.count)))
    expected = int(count[1]) if count else None
    valid_structure = lower("".join(p.header)) == "tüm ilanlar" and p.nav_count == 1
    records = {}
    rejected = 0
    if valid_structure and expected is not None and expected <= MAX_ROWS and len(p.rows) <= MAX_ROWS:
        for row in p.rows:
            institution, title, date_label = [clean("".join(row[k])) for k in ("institution","title","dates")]
            pub = day_month(row["day"], row["month"], today, preceding=True)
            if not (detail_link(row["href"]) and institution and title and pub and len(institution) <= 300 and len(title) <= 500):
                rejected += 1
                continue
            pub_iso = pub.isoformat()
            start, end = listing_dates(date_label, pub)
            aid = SOURCE+"_"+identity(institution, title, pub_iso, date_label)
            if aid in records:
                records[aid]["sbbListingEvidence"]["indistinguishableRows"] += 1
                continue
            rec = dict(id=aid, campaignId=aid, sourceId=SOURCE, sourceIds=[SOURCE],
                       institutionId=SOURCE+"_"+hashlib.sha256(lower(institution).encode()).hexdigest()[:16],
                       officialInstitution=institution, title=institution+" — "+title,
                       publicationDateIso=pub_iso, originalPublicationDateIso=pub_iso,
                       applicationStartDateIso=start, applicationDeadlineIso=end,
                       firstDiscoveryDateIso=now_iso, lastVerifiedIso=None, revisionNumber=1,
                       officialAnnouncementUrl=ROOT, sourceReferences=[ROOT], sbbListingOnly=True,
                       sbbListingEvidence={"title":title,"dateLabel":date_label,"publicationDayMonth":row["day"]+" "+row["month"],
                                           "yearInferredFromListingChronology":True,"indistinguishableRows":1})
            enforce_sbb_review(rec, now_iso)
            records[aid] = rec
    else:
        rejected = len(p.rows)
    accepted = sum(a["sbbListingEvidence"]["indistinguishableRows"] for a in records.values())
    complete = (valid_structure and expected is not None and expected <= MAX_ROWS
                and expected == len(p.rows) == accepted and (expected > 0 or not p.rows))
    return {"announcements":list(records.values()), "positions":[],
            "coverage":{"complete":complete,"expectedListings":expected,"parsedRows":len(p.rows),
                        "acceptedRows":accepted,"uniqueListingGroups":len(records),
                        "indistinguishableRows":accepted-len(records),"rejectedRows":rejected},
            "accessibility_status":"VERIFIED_PUBLIC_SOURCE" if complete or records else "TEMPORARILY_UNAVAILABLE",
            "position_import_capability":"LISTING_DISCOVERY_ONLY",
            "error":None if complete else "SBB_INCOMPLETE_LISTING"}


if __name__ == "__main__":
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser(description="SBB public listing read-only audit")
    parser.add_argument("--html", type=Path, help="Optional browser-saved official HTML (audit only)")
    parser.add_argument("--date", type=date.fromisoformat, help="Capture date for offline audit, YYYY-MM-DD")
    args = parser.parse_args()
    if args.html:
        from datetime import time
        raw = args.html.read_bytes()
        if len(raw) > 4*1024*1024:
            parser.error("HTML exceeds 4 MiB")
        when = datetime.combine(args.date, time(), tzinfo=TZ) if args.date else datetime.now(TZ)
        result = parse_sbb_listing(raw.decode("utf-8-sig", errors="replace"), when)
    else:
        from .live_adapters import run_source_adapter
        result = run_source_adapter(SOURCE)
    print(json.dumps({k:v for k,v in result.items() if k not in ("announcements","positions")}, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result.get("coverage",{}).get("complete") else 2)
