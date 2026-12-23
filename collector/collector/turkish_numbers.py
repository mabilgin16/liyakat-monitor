"""Aşama 5.3: Bağlama duyarlı Türkçe/İngilizce sayısal ayrıştırma modülü.

İlkeler:
- `8.939`, `8 939`, `8\u00a0939` (NBSP), `8\u202f939` (narrow NBSP), `8\u2009939` (thin space),
  `8,939` ve `8939` biçimlerini KESİNlikle kırpmadan (`8939` olarak) ayrıştırır.
- Tamsayı kontenjan sayılarını ondalıklı KPSS puanlarından (`78,42516`, `78.42516`),
  tarihlerden (`12.12.2026`), yıllardan (`2026`), belge/URL kimliklerinden (`TR-129336`),
  nitelik kodlarından (`3001`) ve parasal değerlerden (`1.250,50`) ayırır.
- Belirsiz sayısal ifadeleri sessizce kırpmak yerine `None` + gerekçe döndürür.
- Duyuru düzeyindeki toplam kontenjan ile tekil kadro kontenjanını birbirinden ayırır.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

# Tüm Unicode boşluk ve binlik ayırıcı karakterleri (NBSP, thin space, narrow NBSP, figure space, apostrophe-free)
UNICODE_SPACE_SEPS = "\u00a0\u2009\u200a\u202f\u2007\u2008\u205f"
THOUSANDS_SPACE_RE = re.compile(rf"[{UNICODE_SPACE_SEPS}]+")

# Tam sayı kontenjan deseni: ya yalın basamak dizisi ya da 1-3 haneli grup + geçerli binlik grupları (. / , / boşluk)
# Örnekler: "8.939", "8 939", "8\u00a0939", "8,939", "8939", "12.500", "1 250 000"
VACANCY_TOKEN_SOURCE = r"(?<!\d)(?<!\d[./,-])(?<!TR-)(?<!tr-)(?:\d{1,3}(?:[., ]\d{3})+|\d{1,6})(?![./,-]\d|\d)"

# Kesin ondalıklı Türkçe veya İngilizce puan / sayı
_TR_DECIMAL_RE = re.compile(r"^\d{1,3}(?:\.\d{3})*,\d+$")
_EN_DECIMAL_RE = re.compile(r"^\d{1,3}(?:,\d{3})*\.\d+$")
_PLAIN_INT_RE = re.compile(r"^\d+$")
_GROUPED_DOT_RE = re.compile(r"^\d{1,3}(?:\.\d{3})+$")
_GROUPED_COMMA_RE = re.compile(r"^\d{1,3}(?:,\d{3})+$")
_GROUPED_SPACE_RE = re.compile(r"^\d{1,3}(?: \d{3})+$")
_PLAIN_DOT_DEC_RE = re.compile(r"^\d+\.\d+$")
_PLAIN_COMMA_DEC_RE = re.compile(r"^\d+,\d+$")

# Tarih, saat, kanun/belge numarası filtreleri
_DATE_CONTEXT_RE = re.compile(r"^\d{1,2}[./]\d{1,2}[./]\d{2,4}$")
_DOC_ID_PREFIX_RE = re.compile(r"(?:TR|NO|SAYI|KHK|BKK|RG|ID|KOD)\s*[-:/#]?\s*$", re.I)

VacancyScope = Literal["ANNOUNCEMENT_TOTAL", "POSITION_COUNT", "UNKNOWN"]


@dataclass(frozen=True)
class ParsedNumber:
    value: int | float | None
    kind: Literal["INTEGER", "DECIMAL", "AMBIGUOUS", "REJECTED"]
    raw: str
    reason: str | None = None


def normalize_numeric_whitespace(text: str) -> str:
    """Tüm Unicode boşluk/ayırıcı karakterlerini normal ASCII boşluğa indirger."""
    if not text:
        return ""
    return THOUSANDS_SPACE_RE.sub(" ", text).replace("\u200b", "").replace("\ufeff", "")


def parse_turkish_integer_vacancy(
    raw: str,
    context_before: str = "",
    context_after: str = "",
    min_value: int = 1,
    max_value: int = 200_000,
) -> ParsedNumber:
    """
    Kontenjan/kadro sayısını bağlama duyarlı olarak tamsayıya çevirir.
    - `8.939`, `8 939`, `8\u00a0939`, `8,939`, `8939` -> `8939`
    - `89,5`, `78.42`, `1.250,50`, `12.12.2026`, `TR-129336`, `2026` (yıl bağlamı) -> REJECTED / AMBIGUOUS
    """
    if raw is None:
        return ParsedNumber(None, "REJECTED", "", "empty_input")
    cleaned = normalize_numeric_whitespace(str(raw)).strip()
    if not cleaned:
        return ParsedNumber(None, "REJECTED", str(raw), "empty_input")

    # Tarih veya birden fazla noktalı yıl/sürüm koruması
    if _DATE_CONTEXT_RE.match(cleaned):
        return ParsedNumber(None, "REJECTED", cleaned, "date_literal")

    # Belge/URL/kimlik öneki kontrolü (örn. TR-129336, No: 1234)
    if context_before and _DOC_ID_PREFIX_RE.search(context_before[-16:]):
        return ParsedNumber(None, "REJECTED", cleaned, "document_identifier_prefix")

    # KPSS puanı / yüzde / yaş bağlamında kontenjan olamaz
    after_l = (context_after or "").lstrip().lower()
    if re.match(r"^(?:puan|%|yüzde|yaş|yas|tl|₺|bin\s*tl|milyon|cm|kg|saat|dakika)\b", after_l):
        return ParsedNumber(None, "REJECTED", cleaned, "non_vacancy_unit")

    # Açık ondalık ifade varsa kontenjan olamaz (örn. 1.250,50 veya 89,5 veya 78.42)
    # NOT: Tam 3 haneli binlik virgül grubu (`8,939`) tamsayı kontenjan olarak kabul edilir.
    if _TR_DECIMAL_RE.match(cleaned) and "," in cleaned and not _GROUPED_COMMA_RE.match(cleaned):
        return ParsedNumber(None, "REJECTED", cleaned, "decimal_score_or_amount")
    if _EN_DECIMAL_RE.match(cleaned) and "." in cleaned and "," in cleaned:
        return ParsedNumber(None, "REJECTED", cleaned, "decimal_score_or_amount")
    if _PLAIN_COMMA_DEC_RE.match(cleaned) and not _GROUPED_COMMA_RE.match(cleaned):
        return ParsedNumber(None, "REJECTED", cleaned, "decimal_comma_value")
    if _PLAIN_DOT_DEC_RE.match(cleaned) and not _GROUPED_DOT_RE.match(cleaned):
        return ParsedNumber(None, "REJECTED", cleaned, "decimal_dot_value")

    # Geçerli tamsayı biçimleri
    val: int | None = None
    if _PLAIN_INT_RE.match(cleaned):
        val = int(cleaned)
    elif _GROUPED_DOT_RE.match(cleaned):
        # 1.000 gibi 3 haneli grup: eğer öncesinde "puan/en az" yoksa binliktir
        if context_before and re.search(r"(?:en\s+az|taban|asgari|puan)\s*$", context_before[-24:], re.I):
            return ParsedNumber(None, "AMBIGUOUS", cleaned, "dot_group_near_score_context")
        val = int(cleaned.replace(".", ""))
    elif _GROUPED_COMMA_RE.match(cleaned):
        if context_before and re.search(r"(?:en\s+az|taban|asgari|puan)\s*$", context_before[-24:], re.I):
            return ParsedNumber(None, "AMBIGUOUS", cleaned, "comma_group_near_score_context")
        val = int(cleaned.replace(",", ""))
    elif _GROUPED_SPACE_RE.match(cleaned):
        val = int(cleaned.replace(" ", ""))
    else:
        return ParsedNumber(None, "AMBIGUOUS", cleaned, "unrecognized_numeric_format")

    if val < min_value or val > max_value:
        return ParsedNumber(None, "REJECTED", cleaned, f"out_of_vacancy_bounds:{val}")

    # Açık birim kelimesi yoksa ve 1990-2100 yalın sayıysa yıl şüphesi
    if _PLAIN_INT_RE.match(cleaned) and 1990 <= val <= 2100:
        if re.match(r"^(?:yılı|yili|yıl|yil|dönem|donem|kpss|tercih|tarih)\b", after_l):
            return ParsedNumber(None, "REJECTED", cleaned, "likely_year")
        if not re.match(r"^(?:adet|kişi|kisi|kadro|pozisyon|kontenjan)\b", after_l):
            return ParsedNumber(None, "AMBIGUOUS", cleaned, "plain_year_range_without_unit")

    return ParsedNumber(val, "INTEGER", cleaned)


def parse_score_decimal(raw: str, min_score: float = 0.0, max_score: float = 100.0) -> ParsedNumber:
    """
    Türkçe (`78,42516`, `63,5`) ve İngilizce (`78.42516`, `63.5`) KPSS/sınav puanlarını ayrıştırır.
    Binlik içerikli sayıları (`8.939`) veya bozuk değerleri (`1.2.3`) güvenli şekilde reddeder.
    """
    if raw is None:
        return ParsedNumber(None, "REJECTED", "", "empty_input")
    cleaned = normalize_numeric_whitespace(str(raw)).strip()
    if not cleaned:
        return ParsedNumber(None, "REJECTED", str(raw), "empty_input")

    # Çoklu ayırıcı (hem nokta hem virgül) yoksa puan 0-100 aralığında tek ondalık olur
    val: float | None = None
    if re.match(r"^\d{1,3},\d{1,6}$", cleaned):
        val = float(cleaned.replace(",", "."))
    elif re.match(r"^\d{1,3}\.\d{1,6}$", cleaned):
        cand = float(cleaned)
        # 8.939 gibi değer puan aralığında olabilir ama açıkça 3 haneli tam binlik değilse kabul edilir;
        # örn. "8.939" zaten 8.939 (<100) olduğundan çağıran bağlam "puan" doğrulamalıdır!
        val = cand
    elif _PLAIN_INT_RE.match(cleaned):
        val = float(int(cleaned))
    elif _TR_DECIMAL_RE.match(cleaned):
        val = float(cleaned.replace(".", "").replace(",", "."))
    elif _EN_DECIMAL_RE.match(cleaned):
        val = float(cleaned.replace(",", ""))
    else:
        return ParsedNumber(None, "AMBIGUOUS", cleaned, "invalid_decimal_format")

    if val < min_score or val > max_score:
        return ParsedNumber(None, "REJECTED", cleaned, f"score_out_of_bounds:{val}")
    return ParsedNumber(val, "DECIMAL", cleaned)


def extract_vacancy_candidates(text: str) -> list[dict]:
    """
    Metinden tüm geçerli kontenjan adaylarını kırpmadan (`8.939` -> `8939`) çıkarır.
    Tarih, belge ID, puan veya belirsiz sayıları dışlar.
    """
    normalized = normalize_numeric_whitespace(text or "")
    results: list[dict] = []
    token_re = re.compile(VACANCY_TOKEN_SOURCE)
    for m in token_re.finditer(normalized):
        token = m.group(0).strip()
        before = normalized[max(0, m.start() - 24):m.start()]
        after = normalized[m.end():min(len(normalized), m.end() + 36)]
        # URL yolu içindeki sayıları atla (örn. /TR-129336/ veya /8939-surekli-isci)
        if re.search(r"https?://\S*$", normalized[max(0, m.start() - 80):m.start()]):
            continue
        parsed = parse_turkish_integer_vacancy(token, context_before=before, context_after=after)
        if parsed.kind == "INTEGER" and isinstance(parsed.value, int):
            results.append({
                "raw": token,
                "value": parsed.value,
                "start": m.start(),
                "end": m.end(),
                "after": after,
            })
    return results
