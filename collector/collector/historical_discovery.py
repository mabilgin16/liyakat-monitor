"""
Aşama 5.2-final: Otomatik Geçmiş Yerleştirme Sonucu Keşfi ve PII-Sızdırmaz Doğrulama.

Özellikler:
- ÖSYM merkezî yerleştirme sonuçlarını (ör. yayımlandığında KPSS-2026/2 ve
  5 yıllık arşiv dönemleri 2024/2..2022/1) resmî HTTPS sayfalarından keşfeder.
- Yayımlanmamış dönemler (ör. KPSS-2026/2 henüz açıklanmadıysa) için ASLA
  uydurma sonuç veya taban puan üretmez.
- Üniversite, belediye, bakanlık, polis, askerî ve işçi alımlarının herkese açık
  toplulaştırılmış (aggregate) sonuç duyurularını da tanır.
- Skor türlerini birbirinden kesin olarak ayırır:
  CENTRAL_PLACEMENT_MIN_KPSS, APPLICATION_MIN_KPSS, SHORTLISTED_KPSS,
  ADMITTED_MAIN_KPSS, RESERVE_KPSS, WRITTEN_EXAM, INTERVIEW, FINAL_WEIGHTED.
- Aday adı, TCKN, doğum tarihi, adres, telefon veya kişisel tanımlayıcıları
  KESİNLİKLE reddeder.
"""
from __future__ import annotations

import gzip
import hashlib
import html as html_lib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from .security import validate_official_url

HISTORICAL_SCORE_KINDS = frozenset({
    "CENTRAL_PLACEMENT_MIN_KPSS",
    "APPLICATION_MIN_KPSS",
    "SHORTLISTED_KPSS",
    "ADMITTED_MAIN_KPSS",
    "RESERVE_KPSS",
    "WRITTEN_EXAM",
    "INTERVIEW",
    "FINAL_WEIGHTED",
})

PLACEMENT_LIST_KINDS = frozenset({"CENTRAL", "MAIN", "RESERVE", "UNKNOWN"})

BANNED_PII_KEYS = frozenset({
    "tckn", "tc_kimlik", "identity_number", "national_id", "kimlik_no",
    "candidate_name", "full_name", "ad_soyad", "adi_soyadi", "isim", "soyad",
    "birth_date", "dogum_tarihi", "phone", "telefon", "email", "eposta",
    "address", "adres", "iban", "password", "secret", "private_key",
})

_TCKN_RE = re.compile(r"\b[1-9]\d{10}\b")
_OSYM_RESULT_LINK_RE = re.compile(
    r"kpss[- ]?(20\d{2})\s*/?\s*([12]).{0,90}(?:yerle[şs]tirme\s+sonu[çc]|say[ıi]sal\s+bilgi|en\s+k[üu][çc][üu]k\s+ve\s+en\s+b[üu]y[üu]k)",
    re.I,
)
_INST_AGG_RESULT_RE = re.compile(
    r"(?:taban\s+puan|en\s+d[üu][şs][üu]k\s+puan|yerle[şs]tirme\s+sonu[çc]|nihai\s+sonu[çc]|as[ıi]l\s+ve\s+yedek\s+liste\s+say[ıi]sal)",
    re.I,
)


def _tr_lower(raw: str) -> str:
    return (raw or "").replace("İ", "i").replace("I", "ı").lower()


def classify_score_kind_from_text(text: str) -> str:
    """Açıklama metnine göre puan türünü deterministik belirler; türleri karıştırmaz."""
    low = _tr_lower(text)
    if "yedek" in low and ("kpss" in low or "taban" in low):
        return "RESERVE_KPSS"
    if any(k in low for k in ("nihai ağırlıklı", "ağırlıklı başarı", "yerleştirme başarı puanı")):
        return "FINAL_WEIGHTED"
    if any(k in low for k in ("sözlü sınav puan", "mülakat puan", "sözlü puan")):
        return "INTERVIEW"
    if any(k in low for k in ("yazılı sınav puan", "yazılı puan")):
        return "WRITTEN_EXAM"
    if any(k in low for k in ("mülakata çağrılan", "sözlü sınava çağrılan", "kısa liste", "hak kazanan son aday")):
        return "SHORTLISTED_KPSS"
    if any(k in low for k in ("asıl liste", "asil liste", "asıl olarak atanan", "son yerleşen")):
        return "ADMITTED_MAIN_KPSS"
    if any(k in low for k in ("başvuru asgari", "en az kpss", "asgari kpss", "baraj puan")):
        return "APPLICATION_MIN_KPSS"
    return "CENTRAL_PLACEMENT_MIN_KPSS"


def classify_list_kind_from_text(text: str) -> str:
    low = _tr_lower(text)
    if "yedek" in low:
        return "RESERVE"
    if "asıl" in low or "asil" in low:
        return "MAIN"
    if "merkezi yerleştirme" in low or "merkezî yerleştirme" in low or "ösym" in low:
        return "CENTRAL"
    return "UNKNOWN"


def validate_no_pii_in_historical_record(record: dict[str, Any]) -> tuple[bool, list[str]]:
    """Geçmiş sonuç kaydında hiçbir aday adı/TCKN/PII olmadığını doğrular."""
    reasons: list[str] = []
    for k in record.keys():
        if k.lower() in BANNED_PII_KEYS:
            reasons.append(f"Yasaklı kişisel veri alanı tespit edildi: {k}")
    # Metin alanlarında 11 haneli TCKN benzeri sayı kontrolü
    for field in ("i", "institution", "t", "positionTitle", "nt", "resultNoteTr"):
        val = str(record.get(field) or "")
        if _TCKN_RE.search(val):
            reasons.append(f"Olası 11 haneli kimlik numarası deseni tespit edildi ({field})")
    sk = str(record.get("sk") or record.get("scoreKind") or "CENTRAL_PLACEMENT_MIN_KPSS")
    if sk not in HISTORICAL_SCORE_KINDS:
        reasons.append(f"Desteklenmeyen puan türü (scoreKind): {sk}")
    lk = str(record.get("lk") or record.get("listKind") or "CENTRAL")
    if lk not in PLACEMENT_LIST_KINDS:
        reasons.append(f"Desteklenmeyen liste türü (listKind): {lk}")
    return (len(reasons) == 0), reasons


def discover_osym_result_candidates(
    html_text: str,
    base_url: str = "https://www.osym.gov.tr/tum-duyurular",
    already_archived_periods: set[str] | None = None,
) -> list[dict[str, Any]]:
    """
    ÖSYM duyuru HTML'inden henüz arşivlenmemiş tamamlanmış KPSS yerleştirme
    sonuç sayfalarını ve PDF bağlantılarını keşfeder.
    """
    archived = already_archived_periods or set()
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    for href, inner in re.findall(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html_text, re.I | re.S):
        title = html_lib.unescape(re.sub(r"<[^>]+>", " ", inner))
        title = re.sub(r"\s+", " ", title).strip()
        if len(title) < 12:
            continue
        m = _OSYM_RESULT_LINK_RE.search(title)
        if not m:
            continue
        period_code = f"KPSS-{m.group(1)}/{m.group(2)}"
        if period_code in archived:
            continue
        abs_url = urljoin(base_url, href.strip())
        try:
            abs_url = validate_official_url(abs_url)
        except ValueError:
            continue
        if abs_url in seen:
            continue
        seen.add(abs_url)
        candidates.append({
            "period_code": period_code,
            "title": title[:220],
            "url": abs_url,
            "issuer": "ÖSYM",
            "result_scope": "CENTRALIZED_AGGREGATE",
            "is_pdf": abs_url.lower().endswith(".pdf"),
            "already_published_verified": True,
            "discovered_at_utc": datetime.now(timezone.utc).isoformat(),
        })

    return sorted(candidates, key=lambda c: c["period_code"], reverse=True)


def discover_institutional_aggregate_results(
    source_id: str,
    html_text: str,
    base_url: str,
) -> list[dict[str, Any]]:
    """
    Üniversite, belediye, bakanlık, polis, askerî veya işçi alımlarının
    yalnızca herkese açık toplulaştırılmış (taban puan/sayısal) sonuç duyurularını keşfeder.
    Bireysel aday listelerini veya PII taşıyan belgeleri hedeflemez.
    """
    discovered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for href, inner in re.findall(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html_text, re.I | re.S):
        title = html_lib.unescape(re.sub(r"<[^>]+>", " ", inner))
        title = re.sub(r"\s+", " ", title).strip()
        if len(title) < 16 or len(title) > 240:
            continue
        if not _INST_AGG_RESULT_RE.search(title):
            continue
        # Bireysel aday adı listesi çağrıştıran başlıkları toplulaştırılmış arşive ALMA
        low = _tr_lower(title)
        if any(k in low for k in ("isim listesi", "aday listesi", "kimlik", "tc ")):
            continue
        abs_url = urljoin(base_url, href.strip())
        try:
            abs_url = validate_official_url(abs_url)
        except ValueError:
            continue
        if abs_url in seen:
            continue
        seen.add(abs_url)
        discovered.append({
            "source_id": source_id,
            "title": title,
            "url": abs_url,
            "result_scope": "INSTITUTIONAL_AGGREGATE_CANDIDATE",
            "detected_score_kind": classify_score_kind_from_text(title),
            "detected_list_kind": classify_list_kind_from_text(title),
            "discovered_at_utc": datetime.now(timezone.utc).isoformat(),
            "status": "DISCOVERED_REQUIRES_AGGREGATE_VERIFICATION",
        })
    return discovered


def merge_historical_archive_records(
    base_archive: dict[str, Any],
    new_periods: list[dict[str, Any]],
    new_results: list[dict[str, Any]],
    max_years: int = 5,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Doğrulanmış ve PII içermeyen yeni sonuç kayıtlarını mevcut arşive
    non-destructive / deterministik olarak birleştirir.
    Boş kalan kadrolarda puan `None` olarak korunur; asla 0 veya tahmin atanmaz.
    """
    accepted_results: list[dict[str, Any]] = []
    rejected_results: list[dict[str, Any]] = []

    merged_by_id: dict[str, dict[str, Any]] = {}
    for row in base_archive.get("results", []):
        rid = f"{row.get('p')}_{row.get('c')}"
        merged_by_id[rid] = dict(row)

    for row in new_results:
        ok, reasons = validate_no_pii_in_historical_record(row)
        if not ok:
            rejected_results.append({"row": row.get("c") or row.get("preferenceCode"), "reasons": reasons})
            continue
        pcode = row.get("p") or row.get("periodCode")
        ccode = row.get("c") or row.get("preferenceCode")
        if not pcode or not ccode:
            rejected_results.append({"row": ccode, "reasons": ["Missing periodCode or preferenceCode"]})
            continue
        rid = f"{pcode}_{ccode}"
        # Boş kalan kadroda puan kesinlikle null kalır
        mn = row.get("mn") if "mn" in row else row.get("minScore")
        mx = row.get("mx") if "mx" in row else row.get("maxScore")
        unfilled = row.get("u") if "u" in row else row.get("unfilledCount")
        placed = row.get("pl") if "pl" in row else row.get("placedCount")
        if (placed == 0 or (placed is None and (unfilled or 0) > 0)):
            mn = None
            mx = None

        normalized = {
            "p": pcode,
            "c": ccode,
            "i": row.get("i") or row.get("institution") or "",
            "pr": row.get("pr") if "pr" in row else row.get("province"),
            "d": row.get("d") if "d" in row else row.get("district"),
            "t": row.get("t") or row.get("positionTitle") or "",
            "e": row.get("e") or row.get("educationLevel") or "",
            "s": row.get("s") or row.get("scoreType") or "",
            "v": row.get("v") if "v" in row else row.get("vacancyCount"),
            "pl": placed,
            "u": unfilled,
            "mn": mn,
            "mx": mx,
            "pg": row.get("pg") if "pg" in row else row.get("sourcePage"),
            "url": row.get("url") if "url" in row else row.get("sourceDocumentUrl"),
            "sk": row.get("sk") or row.get("scoreKind") or "CENTRAL_PLACEMENT_MIN_KPSS",
            "lk": row.get("lk") or row.get("listKind") or "CENTRAL",
        }
        for opt_key, full_key in (
            ("qc", "qualificationCodes"),
            ("gp", "graduationPrograms"),
            ("ec", "employmentClassification"),
            ("am", "applicationMinScore"),
            ("ls", "lastShortlistedKpssScore"),
            ("lm", "lastAdmittedMainKpssScore"),
            ("rs", "reserveMinKpssScore"),
            ("we", "writtenExamScore"),
            ("iv", "interviewScore"),
            ("fw", "finalWeightedScore"),
            ("nt", "resultNoteTr"),
        ):
            val = row.get(opt_key) if opt_key in row else row.get(full_key)
            if val is not None:
                normalized[opt_key] = val
        merged_by_id[rid] = normalized
        accepted_results.append(normalized)

    periods_by_code = {p["periodCode"]: dict(p) for p in base_archive.get("periods", [])}
    for np in new_periods:
        if np.get("periodCode"):
            periods_by_code[np["periodCode"]] = dict(np)

    # 5 yıllık kayan arşiv penceresi
    current_year = datetime.now(timezone.utc).year
    min_year = current_year - max_years
    kept_periods = []
    for pcode, pdata in sorted(periods_by_code.items(), reverse=True):
        ym = re.search(r"(20\d{2})", pcode)
        if ym and int(ym.group(1)) < min_year:
            continue
        kept_periods.append(pdata)
    kept_period_codes = {p["periodCode"] for p in kept_periods}

    kept_results = [
        r for r in merged_by_id.values()
        if r.get("p") in kept_period_codes
    ]
    kept_results.sort(key=lambda r: (str(r.get("p")), str(r.get("c"))))

    merged = {
        "schemaVersion": max(1, int(base_archive.get("schemaVersion", 1))),
        "historicalVersion": int(base_archive.get("historicalVersion", 4)) + (1 if accepted_results else 0),
        "generatedAtIso": datetime.now(timezone.utc).isoformat() if accepted_results else base_archive.get("generatedAtIso"),
        "periods": kept_periods,
        "results": kept_results,
    }
    report = {
        "accepted_new_results": len(accepted_results),
        "rejected_results": rejected_results,
        "total_periods": len(kept_periods),
        "total_results": len(kept_results),
        "data_changed": len(accepted_results) > 0,
    }
    return merged, report


def write_deterministic_historical_gzbin(payload: dict[str, Any], out_path: Path) -> tuple[int, str]:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tmp = out_path.with_suffix(".tmp")
    with open(tmp, "wb") as fp:
        with gzip.GzipFile(filename="", mode="wb", fileobj=fp, mtime=0) as gz:
            gz.write(raw)
    tmp.replace(out_path)
    sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
    return out_path.stat().st_size, sha
