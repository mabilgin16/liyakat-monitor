"""Aşama 5.2: Gerçek, izinli resmî kamu alım ilanı adaptörleri ve deterministik tarih/içerik sınıflandırması.

İlkeler:
- Sadece herkese açık HTTPS sayfalar (strict TLS doğrulaması; redirect her adımda allowlist'ten geçer).
- HTTP 403 / CAPTCHA / kimlik doğrulama / TLS hatası kesinlikle aşılmaz.
- Yalnızca gerçekten indirilip doğrulanan ilanlar LIVE_IMPORT_VERIFIED olur.
- Anasayfa HTTP 200 yanıtı tek başına doğrulanmış alım içe aktarımı SAYILMAZ.
- Tarihler Europe/Istanbul saat diliminde güncel tarihe göre yorumlanır; saat kanıtı yoksa saat UYDURULMAZ.
- Sınav sonuçları, kurum içi görevde yükselme, ihale/mal alımı ve genel haberler alım ilanlarından ayrılır.
"""

from __future__ import annotations

import html as html_lib
import re
import ssl
import urllib.error
import urllib.request
from datetime import date, datetime
from typing import Any, Callable
from urllib.parse import urljoin

from .classification import (
    POSITION_CREATING_TYPES,
    SUBSEQUENT_NOTICE_TYPES,
    classify_announcement,
    link_notice_to_original,
    tr_lower as _tr_lower_cls,
)
from .dedup_and_validation import (
    canonical_recruitment_key,
    canonical_source_id,
    content_fingerprint,
    detect_duplicate_announcements,
    normalize_canonical_url,
)
from .models import ISTANBUL_TZ, compute_lifecycle_state, now_istanbul_iso
from .security import sanitize_text, validate_official_url
from .turkish_numbers import (
    VACANCY_TOKEN_SOURCE,
    normalize_numeric_whitespace,
    parse_score_decimal,
    parse_turkish_integer_vacancy,
)
from .universal_classifier import classify_record as _classify_universal

DEFAULT_UA = "LiyakatPublicRecruitmentMonitor/2.0 (+https://github.com/mabilgin16/liyakat-monitor; public-benefit-info)"
MAX_HTML_BYTES = 2_000_000  # ÖSYM (~793 KB) ve İŞKUR Kurum Dışı (~576 KB) kesilmeden okunur
MAX_REDIRECTS = 5

_TR_MONTHS = {
    "ocak": 1, "şubat": 2, "subat": 2, "mart": 3, "nisan": 4,
    "mayıs": 5, "mayis": 5, "haziran": 6, "temmuz": 7, "ağustos": 8,
    "agustos": 8, "eylül": 9, "eylul": 9, "ekim": 10, "kasım": 11,
    "kasim": 11, "aralık": 12, "aralik": 12,
}

_RECRUITMENT_KW = re.compile(
    r"(personel\s+alım|mühendis\s+alım|bilişim\s+personeli|muhasebeci\s+alım|uzman\s+yardımcılığı|"
    r"kadro\s+duyurusu|sözleşmeli\s+personel|öğretim\s+üyesi|öğretim\s+elemanı|memur\s+alım|"
    r"işçi\s+alım|isci\s+alim|yarışma\s+sınavı|ek\s+yerleştirme|kadro\s+ve\s+pozisyonlarına\s+yerleştirme|"
    r"pomem|pmyo|paem|bekçi\s+alım|subay\s+temin|astsubay\s+temin|uzman\s+erbaş|sözleşmeli\s+er|"
    r"infaz\s+ve\s+koruma\s+memuru|gümrük\s+muhafaza|tercih\s+kılavuzu|personel\s+temini|açıktan\s+atama)",
    re.I,
)

# İlan dışı içerik filtreleri (sınav sonucu, ihale, taziye, kurum içi terfi, genel haber)
_PROCUREMENT_RE = re.compile(
    r"(doğrudan\s+temin|mal\s+alım|hizmet\s+alım\s+ihale|yapım\s+işi|dns\s+güvenlik|güvenlik\s+çözümü\s+alım|yazılım\s+alım|"
    r"ekipman\s+alım|araç\s+kiralama|ihale\s+ilan|ihale\s+sonuç|satın\s+alma)",
    re.I,
)
_EXAM_RESULT_RE = re.compile(
    r"(yerleştirme\s+sonuç|sınav\s+sonuç|sözlü\s+sınava\s+girmeye\s+hak\s+kazanan|"
    r"mülakata\s+girmeye\s+hak\s+kazanan|uygulamalı\s+sınava\s+girmeye\s+hak\s+kazanan|"
    r"nihai\s+başarı\s+liste|yedek\s+aday|asıl\s+aday|ataması\s+yapılan|göreve\s+başlama|"
    r"değerlendirme\s+sonuç|evrak\s+teslim\s+duyurusu|sonuçları\s+açıklandı|itiraz\s+sonuç|"
    r"soru\s+ve\s+cevap|cevap\s+anahtar)",
    re.I,
)
_INTERNAL_PROMOTION_RE = re.compile(
    r"(görevde\s+yükselme|unvan\s+değişikliği|kurum\s+içi\s+atama|yer\s+değiştirme\s+kurası|"
    r"tayin\s+duyurusu|naklen\s+atama\s+sonuç)",
    re.I,
)
_GENERAL_NEWS_RE = re.compile(
    r"(son\s+yolculuğuna\s+uğurland|vefat|başsağlığı|taziye|ziyaret\s+etti|toplantı\s+yapıldı|"
    r"atatürk\s+ve|yayınları|hakkında\s+sss|sıkça\s+sorulan|tören|kutlama|mesaj[ıi]$|"
    r"basın\s+açıklaması|kurban\s+bayram|ramazan\s+bayram)",
    re.I,
)
_CANCELLATION_RE = re.compile(
    r"(ilanın\s+iptal|alımın\s+iptal|sınavın\s+iptal|yerleştirmenin\s+iptal|\biptal\s+edilmiştir\b|\biptal\s+duyurusu\b)",
    re.I,
)
_TIME_RE = re.compile(
    r"(?:\bsaat\s+([01]?\d|2[0-3])[:.]([0-5]\d)\b|(?<![\d./-])([01]\d|2[0-3]):([0-5]\d)(?![\d./-]))",
    re.I,
)

# Menü/navigasyon metinleri (gerçek ilan değildir)
_NAV_NOISE_TITLES = {
    "personel temini",
    "personel başkanlığı",
    "kurumdışı kamu işçi alım ilanları",
    "kamu memur alım ilanları",
    "doğrudan temin ilanları",
    "basın duyuruları",
    "duyurular",
    "ilanlar",
    "başvuru kılavuzu",
    "aday işlemleri sistemi",
}

# Kaynak adaptör kayıtları (öncelikli 20+ kaynak)
SOURCE_ADAPTER_CONFIGS: dict[str, dict[str, Any]] = {
    "osym": {
        "institution": "ÖSYM (Ölçme, Seçme ve Yerleştirme Merkezi)",
        "listing_url": "https://www.osym.gov.tr/Duyurular/Index",
        "category": "MERKEZI_YERLESTIRME",
        "href_filter": r"(kpss-|yerlestirme|duyuru|kilavuz)",
        "adapter_kind": "osym_html",
        "position_extraction": "PDF_TABLE_PARSER",
    },
    "sbb_kamuilan": {
        "institution": "Cumhurbaşkanlığı SBB Kamu İlan",
        "listing_url": "https://kamuilan.sbb.gov.tr/",
        "category": "SOZLESMELI_PERSONEL",
        "href_filter": r"(ilan|duyuru|detay)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "kariyer_kapisi": {
        "institution": "Kariyer Kapısı",
        "listing_url": "https://kariyerkapisi.gov.tr/isealim",
        "category": "SOZLESMELI_PERSONEL",
        "href_filter": r"(ilan|duyuru|alim)",
        "adapter_kind": "html_listing",
        "position_extraction": "PORTAL_DISCOVERY_AUTH_REQUIRED_FOR_APPLY",
    },
    "ilan_gov_tr": {
        "institution": "Basın İlan Kurumu (ilan.gov.tr)",
        "listing_url": "https://www.ilan.gov.tr/ilan/kategori/8/kamu-akademik-personel",
        "category": "AKADEMIK_DIGER",
        "href_filter": r"/ilan/\d+",
        "adapter_kind": "html_listing",
        "position_extraction": "SPA_OR_DYNAMIC_REQUIRES_API",
    },
    "iskur": {
        "institution": "İŞKUR",
        "listing_url": "https://www.iskur.gov.tr/duyurular/",
        "category": "ISCI_ALIMI",
        "href_filter": r"/duyurular/",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "iskur_kurum_disi": {
        "institution": "İŞKUR Kurum Dışı Kamu İşçi Alımı",
        "listing_url": "https://www.iskur.gov.tr/ilanlar/kurumdisi-kamu-isci-alim-ilanlari/",
        "category": "ISCI_ALIMI",
        "href_filter": r"(\.pdf|kurumdisi|ilanlar/)",
        "adapter_kind": "iskur_kurum_disi",
        "position_extraction": "DYNAMIC_TABLE_OR_PDF",
    },
    "yerelyonetimler": {
        "institution": "ÇŞB Yerel Yönetimler Genel Müdürlüğü",
        "listing_url": "https://yerelyonetimler.csb.gov.tr/",
        "category": "MEMUR_ALIMI",
        "href_filter": r"(duyuru|ilan|alim)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "resmi_gazete": {
        "institution": "T.C. Resmî Gazete",
        "listing_url": "https://www.resmigazete.gov.tr/",
        "category": "AKADEMIK_DIGER",
        "href_filter": r"/ilanlar/",
        "adapter_kind": "html_listing",
        "position_extraction": "DAILY_INDEX_HTML_PDF",
    },
    "yok": {
        "institution": "YÖK (Yükseköğretim Kurulu)",
        "listing_url": "https://www.yok.gov.tr/tr",
        "category": "AKADEMIK_DIGER",
        "href_filter": r"/announcements/",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "adalet": {
        "institution": "Adalet Bakanlığı (Personel Genel Müdürlüğü)",
        "listing_url": "https://pgm.adalet.gov.tr/",
        "category": "SOZLESMELI_PERSONEL",
        "href_filter": r"SayfaDetay",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "saglik": {
        "institution": "Sağlık Bakanlığı (YHGM)",
        "listing_url": "https://yhgm.saglik.gov.tr/",
        "category": "SAGLIK_PERSONELI",
        "href_filter": r"/TR-\d+",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "msb": {
        "institution": "MSB Personel Temin",
        "listing_url": "https://personeltemin.msb.gov.tr/",
        "category": "ASKERI",
        "href_filter": r"(duyuru|alim|basvuru|kilavuz)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "msb_main": {
        "institution": "Millî Savunma Bakanlığı",
        "listing_url": "https://www.msb.gov.tr/",
        "category": "ASKERI",
        "href_filter": r"(duyuru|alim|personel)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_ONLY",
    },
    "msu": {
        "institution": "Millî Savunma Üniversitesi",
        "listing_url": "https://www.msu.edu.tr/",
        "category": "ASKERI",
        "href_filter": r"(duyuru|alim|basvuru)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_ONLY",
    },
    "pa": {
        "institution": "Polis Akademisi",
        "listing_url": "https://www.pa.edu.tr/",
        "category": "POLISLIK",
        "href_filter": r"(duyuru|pomem|pmyo|paem|alim)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "egm": {
        "institution": "Emniyet Genel Müdürlüğü",
        "listing_url": "https://www.egm.gov.tr/duyurular",
        "category": "POLISLIK",
        "href_filter": r"(duyuru|alim|personel)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "jandarma": {
        "institution": "Jandarma Genel Komutanlığı",
        "listing_url": "https://www.jandarma.gov.tr/",
        "category": "ASKERI",
        "href_filter": r"(duyuru|alim|personeltemin)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "jsga": {
        "institution": "Jandarma ve Sahil Güvenlik Akademisi",
        "listing_url": "https://www.jsga.edu.tr/",
        "category": "ASKERI",
        "href_filter": r"(duyuru|alim|suem|jamyo|myo)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "ptm_jandarma": {
        "institution": "Jandarma Personel Temin Sistemi",
        "listing_url": "https://ptm.jandarma.gov.tr/",
        "category": "ASKERI",
        "href_filter": r"(duyuru|alim|basvuru)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_ONLY",
    },
    "sg": {
        "institution": "Sahil Güvenlik Komutanlığı",
        "listing_url": "https://www.sg.gov.tr/personel-temini",
        "category": "ASKERI",
        "href_filter": r"(temini|alim|duyuru|basvuru|kilavuz)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "cte_adalet": {
        "institution": "Ceza ve Tevkifevleri Genel Müdürlüğü (CTE)",
        "listing_url": "https://cte.adalet.gov.tr/",
        "category": "SOZLESMELI_PERSONEL",
        "href_filter": r"SayfaDetay",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "ogm": {
        "institution": "Orman Genel Müdürlüğü",
        "listing_url": "https://www.ogm.gov.tr/tr/duyurular",
        "category": "SOZLESMELI_PERSONEL",
        "href_filter": r"/duyuru",
        "adapter_kind": "html_listing",
        "position_extraction": "SPA_OR_DYNAMIC_REQUIRES_API",
    },
    "diyanet": {
        "institution": "Diyanet İşleri Başkanlığı",
        "listing_url": "https://www.diyanet.gov.tr/tr-TR",
        "category": "MEMUR_ALIMI",
        "href_filter": r"(insankaynaklari\.diyanet\.gov\.tr/Detay|/Kurumsal/Duyuru)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "gsb": {
        "institution": "Gençlik ve Spor Bakanlığı",
        "listing_url": "https://gsb.gov.tr/tr/duyurular/",
        "category": "SOZLESMELI_PERSONEL",
        "href_filter": r"/tr/haber-detay/",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "ticaret": {
        "institution": "Ticaret Bakanlığı (Gümrük Muhafaza vb.)",
        "listing_url": "https://personel.ticaret.gov.tr/",
        "category": "MEMUR_ALIMI",
        "href_filter": r"(duyuru|alim|personel)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
    "afad": {
        "institution": "AFAD (Afet ve Acil Durum Yönetimi)",
        "listing_url": "https://www.afad.gov.tr/duyurular",
        "category": "SOZLESMELI_PERSONEL",
        "href_filter": r"(duyuru|alim|personel)",
        "adapter_kind": "html_listing",
        "position_extraction": "HTML_LISTING_AND_DETAIL",
    },
}


class _SafeOfficialRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect zincirindeki her hedefi HTTPS ve resmî alan adı allowlist'ine göre doğrular."""

    def __init__(self) -> None:
        super().__init__()
        self._hops = 0

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> urllib.request.Request | None:
        self._hops += 1
        if self._hops > MAX_REDIRECTS:
            raise urllib.error.HTTPError(newurl, code, "Too many redirects", headers, fp)
        abs_url = urljoin(req.full_url, newurl)
        validate_official_url(abs_url)
        return super().redirect_request(req, fp, code, msg, headers, abs_url)


def _current_istanbul_date(reference_date: date | None = None) -> date:
    if reference_date is not None:
        return reference_date
    return datetime.now(ISTANBUL_TZ).date()


def _tr_lower(raw: str) -> str:
    return (raw or "").replace("İ", "i").replace("I", "ı").lower()


def classify_listing_kind(title: str) -> str:
    """Geriye dönük uyumlu yardımcı: Aşama 5.3 deterministik sınıflandırıcısından legacy_listing_kind döndürür."""
    return classify_announcement(title)["legacy_listing_kind"]


def classify_iskur_public_subcategory(title: str, body_text: str = "") -> dict[str, Any]:
    """
    İŞKUR Kurum Dışı Kamu İşçi Alımı alt kategorilerini deterministik olarak ayırır.
    - TYP ve İUP kalıcı kamu istihdamından KESİNlikle ayrılır.
    - KPSS şartı metinde geçmiyorsa ASLA 'KPSS-siz' varsayılmaz (`kpss_status='UNKNOWN'`).
    """
    low = _tr_lower_cls(f"{title} {body_text[:2000]}")
    tags: list[str] = []
    if re.search(r"\btyp\b|toplum\s+yararına\s+program", low):
        tags.append("TYP_PROGRAM")
    if re.search(r"\biup\b|\biüp\b|işgücü\s+uyum\s+program", low):
        tags.append("IUP_PROGRAM")
    if "belediye şirketi" in low or re.search(r"a\.?ş\.?|ltd\.?\s*şti", low):
        tags.append("MUNICIPAL_COMPANY_WORKER")
    if "üniversite" in low:
        tags.append("UNIVERSITY_WORKER")
    if "hastane" in low or "sağlık" in low:
        tags.append("HOSPITAL_WORKER")
    if "kit" in low or "kamu iktisadi" in low or "çaykur" in low or "tmo" in low or "eüaş" in low:
        tags.append("PUBLIC_ENTERPRISE_WORKER")
    if "engelli" in low:
        tags.append("DISABLED_WORKER")
    if "eski hükümlü" in low or "terörle mücadele" in low:
        tags.append("FORMER_CONVICT_OR_TMY")
    if "sürekli işçi" in low or "daimi işçi" in low:
        tags.append("PERMANENT_WORKER")
    if "geçici işçi" in low or "mevsimlik işçi" in low:
        tags.append("TEMPORARY_WORKER")
    if "kura" in low:
        tags.append("LOTTERY_BASED")

    is_typ_or_iup = ("TYP_PROGRAM" in tags or "IUP_PROGRAM" in tags)
    kpss_free_verified = bool(re.search(r"kpss\s*(?:şartı\s+aranma|puanı\s+aranma|şartsız|siz)", low))
    kpss_required = bool(re.search(r"\bkpss\s*(?:p\d{1,3}|puan[ıi]\s*(?:ile|şart))", low))
    if kpss_free_verified:
        kpss_status = "KPSS_FREE_VERIFIED"
    elif kpss_required:
        kpss_status = "KPSS_REQUIRED"
    else:
        kpss_status = "UNKNOWN"

    return {
        "subcategories": sorted(set(tags)),
        "is_typ_or_iup": is_typ_or_iup,
        "is_permanent_public_employment": ("PERMANENT_WORKER" in tags) and not is_typ_or_iup,
        "kpss_status": kpss_status,
        "kpss_free_officially_verified": kpss_free_verified,
    }


def _fetch_html(
    url: str,
    timeout_s: int = 12,
    max_bytes: int = MAX_HTML_BYTES,
    opener: Callable[..., Any] | None = None,
) -> tuple[str, str, int, dict[str, str | None]]:
    validate_official_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_UA})
    if opener is not None:
        resp_cm = opener(req, timeout=timeout_s)
    else:
        ctx = ssl.create_default_context()
        https_handler = urllib.request.HTTPSHandler(context=ctx)
        safe_opener = urllib.request.build_opener(https_handler, _SafeOfficialRedirectHandler())
        resp_cm = safe_opener.open(req, timeout=timeout_s)
    with resp_cm as resp:
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raw = raw[:max_bytes]
        body = raw.decode("utf-8", errors="replace")
        headers = getattr(resp, "headers", {}) or {}
        final_url = resp.geturl() if hasattr(resp, "geturl") else url
        validate_official_url(final_url)
        meta = {
            "etag": headers.get("ETag"),
            "last_modified": headers.get("Last-Modified"),
        }
        status = getattr(resp, "status", 200)
        return body, final_url, status, meta


def _clean_listing_title(raw: str) -> str:
    s = re.sub(r",\s*yeni\s+sekmede\s+açılır.*$", "", raw, flags=re.I).strip()
    s = re.sub(r"^\d{2}\s+(?=20\d{2}\s+Yılı\b)", "", s).strip()
    return sanitize_text(s)


def _format_verified_deadline(y: int, mo: int, d: int, ctx_text: str) -> tuple[str, bool]:
    """Tarih sonuna yalnızca metinde gerçek saat kanıtı varsa saat ekler; aksi hâlde saat UYDURMAZ."""
    date_part = f"{y:04d}-{mo:02d}-{d:02d}"
    tm = _TIME_RE.search(ctx_text)
    if tm:
        hh_s = tm.group(1) if tm.group(1) is not None else tm.group(3)
        mm_s = tm.group(2) if tm.group(2) is not None else tm.group(4)
        hh, mm = int(hh_s), int(mm_s)
        return f"{date_part}T{hh:02d}:{mm:02d}:00+03:00", True
    return date_part, False


def _extract_tr_dates_detailed(
    text: str,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """
    Aşama 5.2 deterministik Türkçe tarih çıkarma.
    - Güncel tarih her zaman Europe/Istanbul saat diliminden alınır (sabit tarih YOKTUR).
    - Saat kanıtı yoksa saati 23:59:59 olarak UYDURMAZ; deadline_time_verified = False bırakır.
    - Yayın, başvuru başlangıç, son başvuru, seçme/sınav ve sonuç tarihlerini birbirinden ayırır.
    """
    today = _current_istanbul_date(reference_date)
    pub_iso: str | None = None
    app_start_iso: str | None = None
    deadline_iso: str | None = None
    deadline_time_verified = False
    selection_date_iso: str | None = None
    result_date_iso: str | None = None

    # 1) Türkçe ay adlı tarih aralıkları (ör. "17-24 Aralık 2026")
    for m_range in re.finditer(
        r"(\d{1,2})\s*[-–]\s*(\d{1,2})\s+([A-Za-zÇĞİÖŞÜçğıöşü]+)\s+(20\d{2})",
        text,
        re.I,
    ):
        d1, d2 = int(m_range.group(1)), int(m_range.group(2))
        mon = _TR_MONTHS.get(m_range.group(3).lower())
        yr = int(m_range.group(4))
        if not mon or yr < 2024:
            continue
        try:
            date(yr, mon, d1)
            date(yr, mon, d2)
        except ValueError:
            continue
        ctx = text[max(0, m_range.start() - 50):min(len(text), m_range.end() + 50)]
        ctx_l = ctx.lower()
        if any(k in ctx_l for k in ("resmî gazete", "resmi gazete", "yönetmelik", "sayılı kanun", "khk")):
            continue
        if any(k in ctx_l for k in ("mülakat", "sözlü sınav", "uygulamalı sınav", "fiziki yeterlilik", "seçme")):
            selection_date_iso = selection_date_iso or f"{yr:04d}-{mon:02d}-{d1:02d}"
            continue
        app_start_iso = app_start_iso or f"{yr:04d}-{mon:02d}-{d1:02d}"
        if deadline_iso is None:
            deadline_iso, deadline_time_verified = _format_verified_deadline(yr, mon, d2, ctx)

    # 2) GG.AA.YYYY veya GG/AA/YYYY tarihleri
    min_year = max(2024, today.year - 1)
    max_year = today.year + 2
    for m in re.finditer(r"\b(\d{2})[./](\d{2})[./](20\d{2})\b", text):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if not (min_year <= y <= max_year and 1 <= mo <= 12 and 1 <= d <= 31):
            continue
        try:
            dt = date(y, mo, d)
        except ValueError:
            continue
        ctx_wide = text[max(0, m.start() - 45):min(len(text), m.end() + 45)]
        ctx_before = _tr_lower(text[max(0, m.start() - 28):m.start()])
        ctx_after = _tr_lower(text[m.end():min(len(text), m.end() + 24)])
        ctx_l = _tr_lower(ctx_wide)
        if any(k in ctx_l for k in ("resmî gazete", "resmi gazete", "yönetmelik", "sayılı kanun", "khk")):
            continue
        if any(k in ctx_before for k in ("yayımlan", "yayınlan")) or any(k in ctx_after for k in ("tarihinde yayımlan", "tarihinde yayınlan")):
            if dt <= today and pub_iso is None:
                pub_iso = f"{y:04d}-{mo:02d}-{d:02d}"
            continue
        if any(k in ctx_l for k in ("sonuç", "açıklanma")):
            if result_date_iso is None:
                result_date_iso = f"{y:04d}-{mo:02d}-{d:02d}"
            continue
        if any(k in ctx_l for k in ("mülakat", "sözlü", "fiziki", "seçme", "parkur", "sınav tarihi")):
            if selection_date_iso is None:
                selection_date_iso = f"{y:04d}-{mo:02d}-{d:02d}"
            continue
        if any(k in ctx_before for k in ("son başvuru", "başvuru bitiş", "bitiş tarihi")) or any(k in ctx_after for k in ("tarihine kadar", "kadar", "saat ")):
            if deadline_iso is None:
                deadline_iso, deadline_time_verified = _format_verified_deadline(y, mo, d, ctx_wide)
            continue
        if any(k in ctx_before for k in ("başvuru başlang", "başvurular")):
            if app_start_iso is None:
                app_start_iso = f"{y:04d}-{mo:02d}-{d:02d}"
            continue
        if dt > today:
            # Gelecek tarih bağlamsızsa asla yayın tarihi sayma
            continue
        if pub_iso is None:
            pub_iso = f"{y:04d}-{mo:02d}-{d:02d}"

    return {
        "publication_date_iso": pub_iso,
        "application_start_date_iso": app_start_iso,
        "application_deadline_iso": deadline_iso,
        "deadline_time_verified": deadline_time_verified,
        "selection_date_iso": selection_date_iso,
        "result_date_iso": result_date_iso,
    }


def _extract_tr_dates_from_text(
    text: str,
    reference_date: date | None = None,
) -> tuple[str | None, str | None]:
    """Geriye dönük uyumlu yardımcı: (publication_date_iso, application_deadline_iso)."""
    d = _extract_tr_dates_detailed(text, reference_date=reference_date)
    return d["publication_date_iso"], d["application_deadline_iso"]


def extract_positions_from_announcement_text(
    announcement_id: str,
    source_id: str,
    institution_name: str,
    title: str,
    body_text: str,
    source_url: str,
    default_category: str,
    announcement_type: str | None = None,
) -> list[dict[str, Any]]:
    """
    Aşama 5.3: İlan detay metninden pozisyon/kontenjan satırlarını bağlama duyarlı
    Türkçe sayı ayrıştırıcıyla (`8.939` -> `8939`, ASLA `939` değil!) çıkarır.
    - Kura, sınav/mülakat sonucu, süre uzatma, düzeltme, evrak teslim ve haberlerden
      ASLA yeni açık kadro üretmez.
    - Duyuru düzeyindeki toplam kontenjan (`ANNOUNCEMENT_TOTAL`) ile tekil kadro
      kontenjanını (`POSITION_COUNT`) açıkça ayırır.
    """
    eff_type = announcement_type or classify_announcement(title, body_text[:400])["announcement_type"]
    if eff_type not in POSITION_CREATING_TYPES and eff_type != "APPLICATION_CLOSED":
        return []

    positions: list[dict[str, Any]] = []
    # Türkçe/İngilizce binlik ayırıcılı tam sayı kontenjan deseni (ör. "8.939 Sürekli İşçi", "8 939 sürekli işçi")
    pattern = re.compile(
        rf"({VACANCY_TOKEN_SOURCE})\s+(?:(adet|kişi|kisi|kadro|pozisyon|kontenjan)\s+)?"
        r"([A-ZÇĞİÖŞÜa-zçğıöşü\(\) ]{0,40}?"
        r"(?:Sürekli\s+İşçi|Daimi\s+İşçi|Geçici\s+İşçi|Mühendis[i]?|Teknisyen[i]?|Tekniker[i]?|"
        r"Bilişim\s+Personeli|Sözleşmeli\s+Personel|Büro\s+Personeli|Destek\s+Personeli|"
        r"Koruma\s+ve\s+Güvenlik\s+Görevlisi|Hemşire|Ebe|Tabip|Diş\s+Tabibi|Muhasebeci|VHKİ|"
        r"İnfaz\s+ve\s+Koruma\s+Memuru|Zabıt\s+Katibi|Şoför|Temizlik\s+Görevlisi|"
        r"Öğretim\s+Üyesi|Araştırma\s+Görevlisi|Öğretim\s+Görevlisi|Uzman\s+Yardımcısı|Memur|İşçi))"
        r"(?![A-Za-zÇĞİÖŞÜçğıöşü])",
        re.I,
    )
    bad_title_prefix = re.compile(
        r"^(yılı|yili|tarihli|sayılı|sayili|dönem|donem|şehit|sehit|dualarla|vefat|cenaze)\b",
        re.I,
    )
    bad_ctx_kw = ("şehid", "şehit", "ebediyet", "vefat", "taziye", "dualarla", "uğurland", "cenaze", "başsağlığı")
    seen_keys: set[str] = set()
    norm_title = normalize_numeric_whitespace(title or "")
    body_slice = normalize_numeric_whitespace((body_text or "")[:16000])
    generic_umbrella = {
        "sözleşmeli personel", "personel", "memur", "işçi",
        "sürekli işçi", "daimi işçi", "geçici işçi",
    }

    def _collect_from(source_text: str, is_body: bool) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if any(k in _tr_lower(source_text[:250]) for k in bad_ctx_kw):
            return out
        for m in pattern.finditer(source_text):
            raw_num = m.group(1)
            unit_word = m.group(2)
            pos_title = sanitize_text(m.group(3)).strip()
            before_ctx = source_text[max(0, m.start() - 24):m.start()]
            after_ctx = f"{unit_word or ''} {pos_title}".strip()
            parsed_num = parse_turkish_integer_vacancy(
                raw_num,
                context_before=before_ctx,
                context_after=after_ctx,
                min_value=1,
                max_value=200_000,
            )
            if parsed_num.kind != "INTEGER" or not isinstance(parsed_num.value, int):
                continue
            count = parsed_num.value
            if not pos_title or bad_title_prefix.search(pos_title):
                continue
            # Örn. "8.939 sürekli işçi" başlığında "işçi" yerine "sürekli işçi" anahtarı korunsun
            norm_key = _tr_lower(pos_title)
            if norm_key in seen_keys:
                continue
            seen_keys.add(norm_key)

            ctx = source_text[max(0, m.start() - 120):min(len(source_text), m.end() + 260)]
            req_ctx = ctx if is_body else f"{ctx} {body_slice[:1200]}"
            ctx_l = _tr_lower(req_ctx)
            edu_levels: list[str] = []
            if "lisansüstü" in ctx_l or "yüksek lisans" in ctx_l or "doktora" in ctx_l:
                edu_levels.append("YUKSEK_LISANS")
            if re.search(r"(?<!ön)\blisans\b", ctx_l):
                edu_levels.append("LISANS")
            if "önlisans" in ctx_l or "ön lisans" in ctx_l:
                edu_levels.append("ONLISANS")
            if "ortaöğretim" in ctx_l or "lise" in ctx_l:
                edu_levels.append("ORTAOGRETIM")

            kpss_types = sorted(set(re.findall(r"\bKPSS\s*[- ]?(P(?:1|3|9[34]|48|121|122|123|124))\b", req_ctx, re.I)))
            kpss_types = [k.upper() for k in kpss_types]
            min_score_match = re.search(r"(?:en\s+az|taban|asgari)[^\d]{0,20}(\d{2,3}(?:[.,]\d{1,5})?)\s*puan", req_ctx, re.I)
            min_score: float | None = None
            if min_score_match:
                ps = parse_score_decimal(min_score_match.group(1), min_score=40.0, max_score=100.0)
                if ps.kind == "DECIMAL" and isinstance(ps.value, float):
                    min_score = ps.value

            kpss_free_verified = bool(
                re.search(r"kpss\s*(?:şartı\s+aranma|puanı\s+aranma|şartsız|siz)", ctx_l)
            )
            is_umbrella = norm_key in generic_umbrella
            vacancy_scope = "ANNOUNCEMENT_TOTAL" if (not is_body or is_umbrella) else "POSITION_COUNT"
            extraction_status = (
                "REQUIREMENTS_VERIFIED"
                if (not is_umbrella and edu_levels and (kpss_types or kpss_free_verified))
                else "REVIEW_REQUIRED"
            )

            pos_id = f"{announcement_id}_{content_fingerprint(pos_title)}"
            out.append({
                "id": pos_id,
                "announcementId": announcement_id,
                "sourceId": source_id,
                "positionTitle": pos_title,
                "positionCode": None,
                "province": None,
                "district": None,
                "vacancyCount": count,
                "vacancyCountRaw": raw_num.strip(),
                "vacancyCountScope": vacancy_scope,
                "contractType": "SOZLESMELI_PERSONEL" if "sözleşmeli" in norm_key else ("ISCI" if "işçi" in norm_key else None),
                "educationCategory": edu_levels[0] if len(edu_levels) == 1 else "",
                "requiredEducationLevels": edu_levels,
                "requiredGraduationPrograms": [],
                "requiredKpssScoreTypes": kpss_types,
                "minimumScore": min_score,
                "kpssFreeOfficiallyVerified": kpss_free_verified,
                "qualificationCodes": [],
                "specialConditions": [],
                "originalRequirementText": sanitize_text(ctx)[:600],
                "originalDocumentUrl": source_url,
                "documentPageNumber": None,
                "extractionStatus": extraction_status,
                "revisionNumber": 1,
                "isCancelled": _CANCELLATION_RE.search(title) is not None,
                "isTestData": False,
            })
            if len(out) >= 25:
                break
        return out

    # Önce gövdedeki çoklu kadro gruplarını çıkar (>=2 grup varsa duyuru toplamını tekil pozisyon sayma!)
    body_positions = _collect_from(body_slice, is_body=True)
    if len(body_positions) >= 2:
        positions = body_positions
    else:
        seen_keys.clear()
        title_positions = _collect_from(norm_title, is_body=False)
        if title_positions:
            positions = title_positions
        else:
            positions = body_positions
    return positions


def collect_html_listing_adapter(
    source_id: str,
    institution_name: str,
    listing_url: str,
    category: str,
    max_items: int = 50,
    max_detail_fetches: int = 12,
    href_filter: str | None = None,
    opener: Callable[..., Any] | None = None,
    reference_date: date | None = None,
    include_non_recruitment: bool = False,
) -> dict[str, Any]:
    """
    Yeniden kullanılabilir, bounded pagination / batch destekli HTML ilan listesi adaptörü.
    Anasayfa HTTP 200 sonucunu doğrulanmış ilan içe aktarımı olarak raporlamaz.
    """
    retrieved_at = now_istanbul_iso()
    try:
        body, final_url, status, meta = _fetch_html(listing_url, opener=opener)
    except urllib.error.HTTPError as e:
        return {
            "source_id": source_id,
            "listing_url": listing_url,
            "accessibility_status": "ACCESS_RESTRICTED" if e.code in (401, 403) else "TEMPORARILY_UNAVAILABLE",
            "status": "ACCESS_RESTRICTED" if e.code in (401, 403) else "TEMPORARILY_UNAVAILABLE",
            "position_import_capability": "UNAVAILABLE",
            "http_status": e.code,
            "error": f"HTTP {e.code}: {e.reason}",
            "announcements": [],
            "positions": [],
            "filtered_out": {},
            "retrieved_at_iso": retrieved_at,
        }
    except Exception as e:
        err = str(e)
        is_tls_or_block = "CERTIFICATE_VERIFY_FAILED" in err or "İzinli olmayan" in err or "Güvenli olmayan" in err
        st = "ACCESS_RESTRICTED" if is_tls_or_block else "TEMPORARILY_UNAVAILABLE"
        return {
            "source_id": source_id,
            "listing_url": listing_url,
            "accessibility_status": st,
            "status": st,
            "position_import_capability": "UNAVAILABLE",
            "http_status": None,
            "error": f"{type(e).__name__}: {err[:160]}",
            "announcements": [],
            "positions": [],
            "filtered_out": {},
            "retrieved_at_iso": retrieved_at,
        }

    records: list[dict[str, Any]] = []
    positions: list[dict[str, Any]] = []
    filtered_out: dict[str, int] = {}
    seen_urls: set[str] = set()
    detail_fetches = 0

    for href, inner in re.findall(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', body, re.I | re.S):
        if len(records) >= max_items:
            break
        clean_text = _clean_listing_title(html_lib.unescape(re.sub(r"<[^>]+>", " ", inner)))
        if len(clean_text) < 16 or len(clean_text) > 260:
            continue

        cls_title = classify_announcement(clean_text)
        ann_type = cls_title["announcement_type"]
        kind = cls_title["legacy_listing_kind"]
        if not include_non_recruitment and ann_type in ("UNRELATED_NEWS", "GENERAL_INFORMATION"):
            filtered_out[ann_type] = filtered_out.get(ann_type, 0) + 1
            continue
        if not include_non_recruitment and ann_type not in POSITION_CREATING_TYPES and ann_type not in SUBSEQUENT_NOTICE_TYPES:
            if ann_type != "UNKNOWN_REVIEW_REQUIRED":
                filtered_out[ann_type] = filtered_out.get(ann_type, 0) + 1
            continue
        if not include_non_recruitment and ann_type == "UNKNOWN_REVIEW_REQUIRED":
            continue

        abs_url = urljoin(final_url, href.strip())
        if href_filter and not re.search(href_filter, abs_url, re.I):
            continue
        try:
            abs_url = validate_official_url(abs_url)
        except ValueError:
            continue
        norm_url = normalize_canonical_url(abs_url)
        if norm_url in seen_urls or norm_url == normalize_canonical_url(final_url):
            continue
        seen_urls.add(norm_url)

        dates = _extract_tr_dates_detailed(clean_text, reference_date=reference_date)
        det_plain = ""
        if detail_fetches < max_detail_fetches and not abs_url.lower().endswith(".pdf"):
            detail_fetches += 1
            try:
                det_body, _, _, _ = _fetch_html(abs_url, timeout_s=8, max_bytes=600_000, opener=opener)
                det_plain = sanitize_text(html_lib.unescape(re.sub(r"<[^>]+>", " ", det_body)))
                det_dates = _extract_tr_dates_detailed(det_plain[:10000], reference_date=reference_date)
                for key in ("publication_date_iso", "application_start_date_iso", "application_deadline_iso", "selection_date_iso", "result_date_iso"):
                    if not dates[key] and det_dates[key]:
                        dates[key] = det_dates[key]
                        if key == "application_deadline_iso":
                            dates["deadline_time_verified"] = det_dates["deadline_time_verified"]
            except Exception:
                pass

        is_cancelled = (ann_type == "APPLICATION_CANCELLED") or (_CANCELLATION_RE.search(clean_text) is not None)
        lifecycle = compute_lifecycle_state(
            dates["application_start_date_iso"],
            dates["application_deadline_iso"],
            is_cancelled=is_cancelled,
            reference_dt=(
                datetime(reference_date.year, reference_date.month, reference_date.day, 12, 0, tzinfo=ISTANBUL_TZ)
                if reference_date else None
            ),
        )
        # Gövde metniyle sınıflandırmayı teyit et (örn. kısa başlıklı cenaze haberi)
        cls_final = classify_announcement(clean_text, body_snippet=det_plain[:600], lifecycle_state=lifecycle)
        ann_type = cls_final["announcement_type"]
        lifecycle = cls_final["lifecycle_state"]
        if not include_non_recruitment and ann_type in ("UNRELATED_NEWS", "GENERAL_INFORMATION"):
            filtered_out[ann_type] = filtered_out.get(ann_type, 0) + 1
            continue

        canon_sid = canonical_source_id(source_id)
        u_cls = _classify_universal(
            title=clean_text,
            institution=institution_name,
            source_id=canon_sid,
            body_snippet=det_plain[:600],
            url=abs_url,
            app_start=dates["application_start_date_iso"],
            app_end=dates["application_deadline_iso"],
            now_iso=retrieved_at,
            explicit_campaign_state="CANCELLED" if is_cancelled else None,
        )
        if not include_non_recruitment and u_cls["isExcludedNonRecruitment"]:
            excl_key = u_cls["announcementEvent"]
            filtered_out[excl_key] = filtered_out.get(excl_key, 0) + 1
            continue
        ann_record = {
            "id": f"{canon_sid}_{content_fingerprint(norm_url)}",
            "source_id": canon_sid,
            "raw_source_id": source_id,
            "institutionId": u_cls["institutionId"],
            "official_institution": u_cls["officialInstitution"],
            "title": clean_text,
            "category": category,
            "listing_kind": cls_final["legacy_listing_kind"],
            "announcement_type": ann_type,
            "employmentType": u_cls["employmentType"],
            "recruitmentMethod": u_cls["recruitmentMethod"],
            "announcementEvent": u_cls["announcementEvent"],
            "universalCategory": u_cls["universalCategory"],
            "triageDisposition": u_cls["triageDisposition"],
            "quarantineReason": u_cls["quarantineReason"],
            "classificationEvidence": u_cls["classificationEvidence"],
            "classificationRulesVersion": u_cls["classificationRulesVersion"],
            "campaignState": u_cls["campaignState"],
            "campaignId": f"{canon_sid}_{content_fingerprint(norm_url)}",
            "parentAnnouncementId": None,
            "notify_policy": "OPPORTUNITY" if u_cls["canNotifyNewOpportunity"] else cls_final["notify_policy"],
            "publication_date_iso": dates["publication_date_iso"],
            "original_publication_date_iso": dates["publication_date_iso"],
            "last_modification_date_iso": None,
            "first_discovery_date_iso": retrieved_at,
            "application_start_date_iso": dates["application_start_date_iso"],
            "application_deadline_iso": dates["application_deadline_iso"],
            "deadline_time_verified": dates["deadline_time_verified"],
            "selection_date_iso": dates["selection_date_iso"],
            "result_date_iso": dates["result_date_iso"],
            "lifecycle_state": lifecycle,
            "official_announcement_url": abs_url,
            "official_application_url": None,
            "original_document_url": abs_url,
            "source_references": [abs_url],
            "source_ids": [source_id],
            "linked_recruitment_id": None,
            "verification_status": "VERIFIED" if abs_url.startswith("https://") else "REVIEW_REQUIRED",
            "last_verified_iso": retrieved_at,
            "revision_number": 1,
            "is_cancelled": is_cancelled,
            "is_test_data": False,
        }
        if source_id in ("iskur", "iskur_kurum_disi"):
            ann_record["iskur_meta"] = classify_iskur_public_subcategory(clean_text, det_plain)
        ann_record["canonical_dedup_key"] = canonical_recruitment_key(ann_record)
        ann_id = ann_record["id"]
        if ann_type in SUBSEQUENT_NOTICE_TYPES:
            linked_id = link_notice_to_original(ann_record, records)
            ann_record["linked_recruitment_id"] = linked_id
            if linked_id:
                ann_record["parentAnnouncementId"] = linked_id
                ann_record["campaignId"] = linked_id
        records.append(ann_record)

        # YALNIZCA yeni/açık/yaklaşan dış alım ilanlarından pozisyon üret (kura/sonuç/uzatma/haber/DHY/statik sayfa ASLA pozisyon üretmez!)
        if cls_final["creates_new_position"] and not u_cls["isExcludedNonRecruitment"] and u_cls["announcementEvent"] == "ORIGINAL_RECRUITMENT":
            extracted_pos = extract_positions_from_announcement_text(
                announcement_id=ann_id,
                source_id=canon_sid,
                institution_name=institution_name,
                title=clean_text,
                body_text=det_plain,
                source_url=abs_url,
                default_category=category,
                announcement_type=ann_type,
            )
            positions.extend(extracted_pos)

    verified_pos_count = sum(1 for p in positions if p.get("extractionStatus") == "REQUIREMENTS_VERIFIED")
    if verified_pos_count > 0:
        pos_cap = "LIVE_POSITION_EXTRACTION"
        src_status = "LIVE_IMPORT_VERIFIED"
    elif positions:
        pos_cap = "PARTIAL_POSITION_EXTRACTION"
        src_status = "VERIFIED_PUBLIC_SOURCE"
    elif records:
        pos_cap = "LISTING_DISCOVERY_ONLY"
        src_status = "VERIFIED_PUBLIC_SOURCE"
    else:
        pos_cap = "LISTING_SHELL_OR_NO_ACTIVE_RECRUITMENT"
        src_status = "VERIFIED_PUBLIC_SOURCE"

    return {
        "source_id": source_id,
        "listing_url": listing_url,
        "resolved_url": final_url,
        "http_status": status,
        "supports_etag": bool(meta.get("etag")),
        "supports_last_modified": bool(meta.get("last_modified")),
        "accessibility_status": "VERIFIED_PUBLIC_SOURCE",
        "position_import_capability": pos_cap,
        "status": src_status,
        "announcements": records,
        "positions": positions,
        "filtered_out": filtered_out,
        "retrieved_at_iso": retrieved_at,
        "body_len_bytes": len(body.encode("utf-8")),
    }


def run_source_adapter(
    source_id: str,
    endpoint_override: str | None = None,
    opener: Callable[..., Any] | None = None,
    max_items: int = 50,
    max_detail_fetches: int = 12,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Belirtilen source_id için doğru adaptörü çalıştırır."""
    if source_id == "sbb_kamuilan":
        from .sbb_adapter import ROOT, TZ, parse_sbb_listing, trusted_root
        endpoint = endpoint_override or ROOT
        try:
            if not trusted_root(endpoint):
                raise ValueError("Invalid SBB root")
            body, final, status, _ = _fetch_html(endpoint, max_bytes=4*1024*1024, opener=opener)
            if status != 200 or not trusted_root(final):
                raise ValueError("SBB response was not the official root")
            now = datetime.combine(reference_date, datetime.min.time(), tzinfo=TZ) if reference_date else datetime.now(TZ)
            return {"source_id": source_id, "http_status": status, **parse_sbb_listing(body, now)}
        except Exception as exc:
            status = getattr(exc, "code", None)
            return {"source_id": source_id, "http_status": status, "announcements": [], "positions": [],
                    "accessibility_status": "ACCESS_RESTRICTED" if status in (401,403,429) else "TEMPORARILY_UNAVAILABLE",
                    "position_import_capability": "UNAVAILABLE", "error": "SBB_LISTING_UNAVAILABLE",
                    "coverage": {"complete": False}}
    cfg = SOURCE_ADAPTER_CONFIGS.get(source_id)
    if not cfg:
        if endpoint_override:
            return collect_html_listing_adapter(
                source_id=source_id,
                institution_name=source_id,
                listing_url=endpoint_override,
                category="AKADEMIK_DIGER",
                max_items=max_items,
                max_detail_fetches=max_detail_fetches,
                opener=opener,
                reference_date=reference_date,
            )
        return {
            "source_id": source_id,
            "status": "REFERENCE_ONLY",
            "accessibility_status": "REFERENCE_ONLY",
            "position_import_capability": "REFERENCE_ONLY",
            "announcements": [],
            "positions": [],
            "retrieved_at_iso": now_istanbul_iso(),
        }
    return collect_html_listing_adapter(
        source_id=source_id,
        institution_name=cfg["institution"],
        listing_url=endpoint_override or cfg["listing_url"],
        category=cfg["category"],
        max_items=max_items,
        max_detail_fetches=max_detail_fetches,
        href_filter=cfg.get("href_filter"),
        opener=opener,
        reference_date=reference_date,
    )


def collect_additional_live_sources(max_items_per_source: int = 25) -> dict[str, Any]:
    """Erişilebilir resmî kaynaklardan sınırlı ve gerçek canlı alım ilanlarını toplar."""
    adapter_ids = ["adalet", "diyanet", "iskur", "yok", "saglik", "resmi_gazete", "cte_adalet", "egm", "jandarma", "jsga", "sg"]
    results = []
    all_announcements = []
    all_positions = []
    for sid in adapter_ids:
        res = run_source_adapter(sid, max_items=max_items_per_source, max_detail_fetches=6)
        results.append(res)
        all_announcements.extend(res["announcements"])
        all_positions.extend(res["positions"])

    deduped, merges = detect_duplicate_announcements(all_announcements)
    return {
        "adapter_results": results,
        "total_collected": len(all_announcements),
        "total_deduped": len(deduped),
        "total_positions_extracted": len(all_positions),
        "cross_source_duplicates_merged": len(merges),
        "announcements": deduped,
        "positions": all_positions,
    }
