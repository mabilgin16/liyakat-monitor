"""Strict result-release notices. No recruitment or individual result claims."""
from html.parser import HTMLParser
import re
import unicodedata
from urllib.parse import urljoin, urlsplit, urldefrag

BUILD = "STAGE_5_8_FINAL"

def official_osym_url(value, detail=False):
    try:
        u = urlsplit(value)
        return (u.scheme == "https" and u.netloc.lower() in {"osym.gov.tr", "www.osym.gov.tr"}
                and (not detail or (u.path not in {"", "/"} and not u.path.lower().endswith((".pdf", ".zip")))))
    except (ValueError, TypeError):
        return False

def normalized(s):
    return " ".join("".join(c for c in unicodedata.normalize("NFKD", s.lower().replace("ı", "i")) if not unicodedata.combining(c)).split())

class Anchors(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.href = None
        self.parts = []
        self.links = []
    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.parts = []
    def handle_data(self, data):
        if self.href is not None:
            self.parts.append(data)
    def handle_endtag(self, tag):
        if tag == "a" and self.href is not None:
            self.links.append((self.href, " ".join(self.parts)))
            self.href = None

def discover_results(html, source_url, observed_at):
    if not official_osym_url(source_url):
        return []
    parser = Anchors()
    parser.feed(html)
    found = {}
    for href, title in parser.links:
        t = normalized(title)
        periods = set(re.findall(r"\bkpss\s*[-–:]?\s*(20\d{2})\s*/\s*([12])\b", t))
        if len(periods) != 1 or not re.search(r"\byerlestirme sonuclari aciklandi\b|\byerlestirme sonuclarinin aciklanmasi\b", t):
            continue
        if re.search(r"\b(?:aciklanmadi|aciklanacak|bekleniyor|iptal|duzeltme|itiraz|mi|mu|ne zaman)\b|\?", t):
            continue
        url = urldefrag(urljoin(source_url, href))[0]
        if not official_osym_url(url, detail=True):
            continue
        year, term = next(iter(periods))
        period = f"KPSS-{year}/{term}"
        aid = f"osym_result_{year}_{term}"
        found.setdefault(aid, {"id": aid, "kind": "KPSS_PLACEMENT_RESULT", "period": period,
            "title": f"{period} yerleştirme sonuçları açıklandı",
            "officialAnnouncementUrl": url, "firstObservedAtIso": observed_at,
            "verificationStatus": "VERIFIED_OFFICIAL_LISTING", "notificationPolicy": "GENERAL_RESULT_UPDATE"})
    return [found[k] for k in sorted(found)]
