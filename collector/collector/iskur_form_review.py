"""Bounded document-level EK-1 review evidence. No eligibility-grade promotion."""
from __future__ import annotations
import re
from .iskur_ek1_evidence import norm, structural_form

VERSION = 1

def clean(s):
    return re.sub(r"\s+", " ", norm(s)).strip()

def page_features(page):
    raw = norm(page.get("text", ""))
    s = clean(raw)
    # OCR spelling variants are bounded to the explicit labels/condition verbs.
    genders = set()
    for m in re.finditer(r"\b(?:cinsiyeti\s+)?(bayan|kadin|erkek)\s+(?:olmak|personel\s+alimi)", s):
        genders.add("MALE" if m[1] == "erkek" else "FEMALE")
    pairs = {(int(a),int(b)) for a,b in re.findall(r"\b(\d{1,4})\s+asil\s+(?:(?:ile|ve)\s+)?(\d{1,4})\s+yedek\b", s) if 0<int(a)<=5000 and 0<=int(b)<=5000}
    # Only explicit residency clauses, not address or documentation fields.
    resid = []
    for m in re.finditer(r"\b([a-z]{2,30})\s+i[l1][cg]e(?:si(?:nde|ne)?|leri|sin[di]e)?\b.{0,90}?\bikamet\s+ediyor\s+(?:[|\W]*\d*\s*)?olmak", s):
        clause = s[max(0,m.start()-40):m.end()]
        duration = re.search(r"\b(\d{1,2})\s*(?:\([a-z0-9]+\)\s*)?(ay(?:dir)?|yil)\b",clause)
        if not duration: continue
        # A duration immediately before a district or within this condition.
        months = int(duration[1])*(12 if duration[2]=="yil" else 1)
        if not 1<=months<=120: continue
        alt = bool(re.search(r"\b(?:n[uoi]+fusu\w*|n[doui]+fusu\w*)\s+kay[ihtl]+\s+olmak\s+veya\b",clause))
        if "veya" in clause and not alt: continue
        resid.append((m[1],months,"REGISTRATION_OR_RESIDENCE" if alt else "RESIDENCE"))
    # Numbered continuation must start with the next condition, never attach a
    # different form or a cover; stop at the first reset into document checklist.
    nums=[]
    for line in raw.splitlines():
        if "hizmet merkezi" in line: continue
        m=re.match(r"\s*(?:[a-z_*]\s+)?(\d{1,2})\s*[)\-]\s*",line)
        if not m:
            m=re.search(r"\b(\d{1,2})\)\s+\d{2}[-–]",line)
        if m:
            n=int(m[1])
            if nums and n<=nums[-1]: break
            nums.append(n)
    closing=bool(re.search(r"\b(?:adi\s+soyadi|form\s*onay\s*bilgileri|not:\s*bu\s+form)\b",s))
    explicit_cont=bool(re.search(r"\balinacak\s+personelde\s+aranacak\s+sartlar\b",s))
    form=structural_form(raw) or bool(re.search(r"\bek\s*[-–]?\s*1\b",s) and re.search(r"\bkurum\s+adi",s))
    cover=bool(not form and re.search(r"\b(?:yazimiz\s+ekinde|geregini\s+rica)",s))
    driver=bool(re.search(r"\bb\s+sinifi\s+s[uio]+r[uio]+c(?:t?[uio]+|ti)\s+belgesi",s))
    manual=bool(re.search(r"\bmanuel\s+ara[cg]",s))
    years=re.search(r"\b(\d{1,2})\s+yildan\s+az\s+olmayacak",s) if driver else None
    return {"version":VERSION,"gender":next(iter(genders)) if len(genders)==1 else "UNKNOWN",
            "genderConflict":len(genders)>1,"countPair":list(next(iter(pairs))) if len(pairs)==1 else None,
            "countConflict":len(pairs)>1,"reserveReplacementOnly":bool(re.search(r"asil\s+adayin.{0,180}yedek\s+adayin\s+ise\s+baslatil",s)),"residence":[list(x) for x in sorted(set(resid))],
            "numberStart":nums[0] if nums else None,"numberEnd":nums[-1] if nums else None,
            "closing":closing,"explicitContinuation":explicit_cont,"form":form,"cover":cover,
            "driverB":driver,"driverManual":driver and manual,"driverYears":int(years[1]) if years and 1<=int(years[1])<=30 else None}

def group_document(it, safe_candidates):
    ev=it.get("page_evidence") or {}; total=it.get("total_pages")
    if type(total) is not int or not 1<=total<=100: return [], []
    groups=[]; unassigned=[]; current=None
    for n in range(1,total+1):
        e=ev.get(str(n),{}); f=e.get("formReview") or {}
        if f.get("version")!=VERSION:
            current=None; unassigned.append(n); continue
        c=safe_candidates(e.get("ek1Candidates"),n)
        if c and not f.get("cover"):
            current={"title":c[0]["title"],"advertisedOpenQuota":c[0]["quota"],"formPage":n,"pages":[n],"features":[f]}
            groups.append(current)
        elif f.get("cover"):
            current=None
        elif current and not f.get("form") and not current["features"][-1].get("closing") and current["pages"][-1]==n-1:
            prev=current["features"][-1].get("numberEnd"); start=f.get("numberStart")
            gap = type(prev) is int and type(start) is int and start==prev+2 and f.get("closing") and f.get("numberEnd",0)>start
            if (f.get("explicitContinuation") and not prev) or (type(prev) is int and type(start) is int and start==prev+1) or gap:
                if gap: current["conditionNumberGap"]=True
                current["pages"].append(n);current["features"].append(f)
            else:
                current=None;unassigned.append(n)
        else:
            current=None;unassigned.append(n)
    rows=[]
    institution=clean((it.get("listing") or {}).get("officialInstitution",""))
    for g in groups:
        fs=g.pop("features"); genders={f["gender"] for f in fs if f.get("gender") in {"MALE","FEMALE"}}
        pairs={tuple(f["countPair"]) for f in fs if isinstance(f.get("countPair"),list) and len(f["countPair"])==2 and all(type(x) is int and 0<=x<=5000 for x in f["countPair"])}
        conflict=any(f.get("countConflict") for f in fs) or len(pairs)>1
        primary,reserve=next(iter(pairs)) if len(pairs)==1 else (None,None)
        conflict=conflict or (primary is not None and primary!=g["advertisedOpenQuota"])
        residences=set()
        for f in fs:
            for r in f.get("residence",[]):
                if isinstance(r,list) and len(r)==3 and isinstance(r[0],str) and re.fullmatch(r"[a-z]{2,30}",r[0]) and re.search(r"\b"+r[0]+r"\b",institution) and type(r[1]) is int and 1<=r[1]<=120 and r[2] in {"REGISTRATION_OR_RESIDENCE","RESIDENCE"}:
                    residences.add(tuple(r))
        driver_years={f["driverYears"] for f in fs if type(f.get("driverYears")) is int and 1<=f["driverYears"]<=30}
        gender_conflict=len(genders)>1 or any(f.get("genderConflict") for f in fs)
        row={**g,"genderCandidate":next(iter(genders)) if len(genders)==1 and not gender_conflict else "UNKNOWN",
             "genderConflict":gender_conflict,"primaryQuotaCandidate":primary,"reserveQuotaCandidate":reserve,"quotaConflict":conflict,
             "reserveReplacementOnly":any(f.get("reserveReplacementOnly") for f in fs),
             "residenceCandidate":dict(district=next(iter(residences))[0],minimumMonths=next(iter(residences))[1],mode=next(iter(residences))[2]) if len(residences)==1 else None,
             "residenceConflict":len(residences)>1,
             "continuationClosed":bool(fs[-1].get("closing")),
             "conditionNumberGap":bool(g.get("conditionNumberGap")),
             "driverLicenceBCandidate":any(f.get("driverB") for f in fs),"manualVehicleCandidate":any(f.get("driverManual") for f in fs),
             "driverLicenceYearsCandidate":next(iter(driver_years)) if len(driver_years)==1 else None,
             "verificationStatus":"REVIEW_REQUIRED","notifyPolicy":"NONE"}
        rows.append(row)
    for row in rows:
        row["identityConflict"]=sum(x["title"]==row["title"] and (x["genderCandidate"]==row["genderCandidate"] or "UNKNOWN" in (x["genderCandidate"],row["genderCandidate"])) for x in rows)>1
        row["requirementsStatus"]="UNKNOWN"
        row["quotaForReview"]=None if row["quotaConflict"] or row["identityConflict"] or unassigned or row["conditionNumberGap"] or not row["continuationClosed"] or it.get("status")!="COMPLETED" else row["advertisedOpenQuota"]
    return rows,unassigned
