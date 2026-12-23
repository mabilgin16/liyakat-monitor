"""16 resmî kaynak için modüler adaptör ve erişim denetimi (audit) katmanı."""

from __future__ import annotations

import ssl
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

from .models import now_istanbul_iso
from .security import validate_official_url

DEFAULT_UA = "LiyakatCollector/2.0 (+https://github.com/liyakat-app; public-benefit-info)"


@dataclass
class SourceAuditSpec:
    id: str
    name: str
    url: str
    is_primary: bool
    formats: list[str]
    recommended_interval_min: int = 60
    auth_required_for_apply: bool = False
    rss_detected: bool = False
    authorized_api_verified: bool = False


ALL_16_SOURCES: list[SourceAuditSpec] = [
    SourceAuditSpec("osym", "ÖSYM", "https://osym.gov.tr", True, ["HTML", "PDF", "XLSX"]),
    SourceAuditSpec("kamuilan_sbb", "SBB Kamu İlan", "https://kamuilan.sbb.gov.tr", True, ["HTML", "PDF"]),
    SourceAuditSpec("yerelyonetimler_csb", "ÇŞB Yerel Yönetimler", "https://yerelyonetimler.csb.gov.tr", True, ["HTML", "PDF"]),
    SourceAuditSpec("ilan_gov", "Basın İlan Kurumu", "https://ilan.gov.tr", True, ["HTML", "RSS"]),
    SourceAuditSpec("kariyerkapisi", "Kariyer Kapısı", "https://kariyerkapisi.gov.tr", True, ["HTML"], auth_required_for_apply=True),
    SourceAuditSpec("iskur", "İŞKUR", "https://iskur.gov.tr", True, ["HTML", "CSV"]),
    SourceAuditSpec("resmigazete", "Resmî Gazete", "https://resmigazete.gov.tr", True, ["HTML", "PDF"]),
    SourceAuditSpec("yok", "YÖK", "https://yok.gov.tr", False, ["HTML", "PDF"]),
    SourceAuditSpec("adalet", "Adalet Bakanlığı", "https://adalet.gov.tr", False, ["HTML", "PDF"]),
    SourceAuditSpec("saglik", "Sağlık Bakanlığı", "https://saglik.gov.tr", False, ["HTML", "PDF", "XLSX"]),
    SourceAuditSpec("personeltemin_msb", "MSB Personel Temin", "https://personeltemin.msb.gov.tr", False, ["HTML", "PDF"]),
    SourceAuditSpec("pa_edu", "Polis Akademisi", "https://pa.edu.tr", False, ["HTML", "PDF"]),
    SourceAuditSpec("jandarma", "Jandarma Genel Komutanlığı", "https://jandarma.gov.tr", False, ["HTML", "PDF"]),
    SourceAuditSpec("ogm", "Orman Genel Müdürlüğü", "https://ogm.gov.tr", False, ["HTML", "PDF"]),
    SourceAuditSpec("diyanet", "Diyanet İşleri Başkanlığı", "https://diyanet.gov.tr", False, ["HTML", "PDF"]),
    SourceAuditSpec("gsb", "Gençlik ve Spor Bakanlığı", "https://gsb.gov.tr", False, ["HTML", "PDF"]),
]


def audit_single_source(spec: SourceAuditSpec, timeout_s: int = 8) -> dict:
    validate_official_url(spec.url)
    ctx = ssl.create_default_context()
    headers = {"User-Agent": DEFAULT_UA}
    result = {
        **asdict(spec),
        "audited_at_iso": now_istanbul_iso(),
        "http_status": None,
        "resolved_url": None,
        "supports_etag": False,
        "supports_last_modified": False,
        "robots_txt_present": False,
        "integration_status": "NOT_VERIFIED",
        "notes": "",
    }
    try:
        req = urllib.request.Request(spec.url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s, context=ctx) as resp:
            result["http_status"] = resp.status
            result["resolved_url"] = resp.geturl()
            result["supports_etag"] = bool(resp.headers.get("ETag"))
            result["supports_last_modified"] = bool(resp.headers.get("Last-Modified"))
            result["integration_status"] = "VERIFIED_PUBLIC_SOURCE"
            body_head = resp.read(32768).decode("utf-8", errors="ignore").lower()
            result["rss_detected"] = ("application/rss+xml" in body_head) or ("rel=\"alternate\"" in body_head and "rss" in body_head)
    except urllib.error.HTTPError as e:
        result["http_status"] = e.code
        result["resolved_url"] = e.geturl()
        if e.code in (401, 403):
            result["integration_status"] = "ACCESS_RESTRICTED"
            result["notes"] = f"HTTP {e.code}: erişim kısıtı aşılmaz; yalnızca resmî bağlantı/manuel içe aktarım."
        else:
            result["integration_status"] = "TEMPORARILY_UNAVAILABLE"
            result["notes"] = f"HTTP {e.code}: {e.reason}"
    except Exception as e:
        err_str = str(e)
        if "CERTIFICATE_VERIFY_FAILED" in err_str:
            result["integration_status"] = "ACCESS_RESTRICTED"
            result["notes"] = "SSL sertifika doğrulaması başarısız; doğrulama devre dışı bırakılmadı."
        else:
            result["integration_status"] = "TEMPORARILY_UNAVAILABLE"
            result["notes"] = f"{type(e).__name__}: {err_str[:120]}"
    return result


def audit_all_sources(delay_s: float = 0.25) -> list[dict]:
    items = []
    for spec in ALL_16_SOURCES:
        items.append(audit_single_source(spec))
        time.sleep(delay_s)
    return items
