"""Dönem bağımsız ÖSYM belge keşfi, TABLO-1/2/3 kadro çıkarımı ve nitelik/mezuniyet kodu ayrıştırıcısı."""

from __future__ import annotations

import html as html_lib
import re
from pathlib import Path
from urllib.parse import urljoin

from .models import DiscoveredDocument, ParsedGraduationProgram, ParsedPosition, ParsedQualificationCode, now_istanbul_iso
from .pdf_pipeline import extract_pages_with_ghostscript, needs_ocr_review
from .security import sanitize_text, validate_official_url

DOC_CLASSIFICATION_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("TABLE_SECONDARY", ("tablo-1", "tablo 1", "ortaöğretim mezunlarının tercihleri", "ortaogretim-mezunlarinin")),
    ("TABLE_ASSOCIATE", ("tablo-2", "tablo 2", "ön lisans mezunlarının tercihleri", "on-lisans-mezunlarinin")),
    ("TABLE_BACHELOR", ("tablo-3", "tablo 3", "lisans mezunlarının tercihleri", "lisans-mezunlarinin")),
    ("QUALIFICATION_CODES_SECONDARY", ("ortaöğretim mezunları için nitelik", "ortaogretim-mezunlari-cin-nitelik")),
    ("QUALIFICATION_CODES_ASSOCIATE", ("ön lisans mezunları için nitelik", "on-lisans-mezunlari-cin-nitelik")),
    ("QUALIFICATION_CODES_BACHELOR", ("lisans mezunları için nitelik", "lisans-mezunlari-cin-nitelik")),
    ("GRADUATION_PROGRAMS_SECONDARY", ("mezun olunan ortaöğretim", "mezun-olunan-ortaogretim")),
    ("GRADUATION_PROGRAMS_ASSOCIATE", ("mezun olunan ön lisans", "mezun-olunan-on-lisans")),
    ("GRADUATION_PROGRAMS_BACHELOR", ("mezun olunan lisans", "mezun-olunan-lisans")),
    ("SPECIAL_CONDITIONS", ("özel koşullar", "ozel-kosullar")),
    ("CORRECTION_REVISION", ("düzeltme", "duzeltme", "ek açıklama", "revizyon")),
    ("HISTORICAL_RESULTS", ("sayısal bilgiler", "en küçük", "en büyük")),
    ("GENERAL_GUIDE", ("genel bilgiler", "genel-bilgiler", "tercih kılavuzu")),
]


def classify_osym_document(url: str, title: str) -> str | None:
    haystack = f"{url} {title}".lower()
    if "yasakli-ve-izinli-belgeler" in haystack:
        return None
    for doc_type, patterns in DOC_CLASSIFICATION_RULES:
        if any(p in haystack for p in patterns):
            return doc_type
    return None


def discover_osym_documents(page_html: str, page_url: str, period_code: str) -> list[DiscoveredDocument]:
    """Döneme sabitlenmeden HTML içindeki tüm resmî PDF/XLS/XLSX bağlantılarını keşfeder."""
    discovered: list[DiscoveredDocument] = []
    seen_urls: set[str] = set()
    pattern = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
    for href, inner in pattern.findall(page_html):
        href_clean = href.strip()
        if not any(ext in href_clean.lower() for ext in (".pdf", ".xls", ".xlsx", ".csv")):
            continue
        abs_url = urljoin(page_url, href_clean)
        try:
            abs_url = validate_official_url(abs_url)
        except ValueError:
            continue
        if abs_url in seen_urls:
            continue
        title = sanitize_text(html_lib.unescape(re.sub(r"<[^>]+>", " ", inner)))
        doc_type = classify_osym_document(abs_url, title)
        if not doc_type:
            continue
        seen_urls.add(abs_url)
        discovered.append(
            DiscoveredDocument(
                source_id="osym",
                period_code=period_code,
                doc_type=doc_type,
                title=title or doc_type,
                original_url=abs_url,
                resolved_url=abs_url,
                retrieved_at_iso=now_istanbul_iso(),
            )
        )
    return discovered


def _find_column_bounds(pages: list[str]) -> dict[str, tuple[int, int]] | None:
    """TABLO-1/2/3 gerçek başlık satırından dinamik sütun pozisyonlarını tespit eder."""
    for page in pages[:3]:
        for line in page.splitlines():
            upper = line.upper()
            if "ÖSYM" in upper and "KURUM ADI" in upper and "ADET" in upper:
                idx_sbb = upper.find("SBB")
                idx_adi = upper.find("KURUM ADI")
                idx_emp = upper.find("İSTİHDAM")
                if idx_emp < 0:
                    idx_emp = upper.find("KADRO TİPİ")
                idx_unvan = upper.find("KADRO-ÜNVANI")
                if idx_unvan < 0:
                    idx_unvan = upper.find("UNVAN")
                idx_il = upper.find(" İL ")
                if idx_il < 0:
                    idx_il = upper.find("İL")
                else:
                    idx_il += 1
                idx_ilce = upper.find("İLÇE")
                idx_birim = upper.find("BİRİM")
                idx_teskilat = upper.find("TEŞK")
                idx_hizmet = upper.find("HİZMET")
                idx_derece = upper.find("DERECE")
                idx_adet = upper.find("ADET")
                idx_nit = upper.find("NIT1")
                if idx_nit < 0:
                    idx_nit = upper.find("NİT1")
                if idx_nit < 0:
                    idx_nit = idx_adet + 5
                if idx_adi > 0 and idx_unvan > idx_adi and idx_adet > idx_unvan:
                    return {
                        "pref": (0, max(12, idx_sbb - 1)),
                        "kurum_kodu": (max(0, idx_sbb - 2), max(idx_sbb + 8, idx_adi - 3)),
                        "kurum_adi": (max(0, idx_adi - 12), max(idx_emp - 2, idx_adi + 12)),
                        "sinif": (max(0, idx_emp - 2), max(idx_unvan - 2, idx_emp + 10)),
                        "unvan": (max(0, idx_unvan - 4), max(idx_il - 2, idx_unvan + 10)),
                        "il": (max(0, idx_il - 6), max(idx_ilce - 2, idx_il + 8)),
                        "ilce": (max(0, idx_ilce - 6), max((idx_birim if idx_birim > 0 else idx_teskilat) - 2, idx_ilce + 8)),
                        "teskilat": (max(0, idx_teskilat - 2), max((idx_hizmet if idx_hizmet > 0 else idx_adet) - 2, idx_teskilat + 6)),
                        "adet": (max(0, idx_adet - 2), max(idx_nit - 1, idx_adet + 5)),
                        "nitelik": (max(0, idx_nit - 1), 999),
                    }
    return None


def _is_header_or_footer(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    upper = s.upper()
    if re.fullmatch(r"\d+\s*/\s*\d+", s):
        return True
    if s.startswith("*Aranan") or "ARANAN NİTELİKLERİ MUTLAKA" in upper:
        return True
    if re.match(r"^\d+\s+KPSS\s+20\d{2}", s):
        return True
    if upper in ("SINIFI", "KODU KAYIT NO ŞEKLİ SINIFI", "NİTELİK"):
        return True
    if any(tok in upper for tok in (
        "TERCİH KODU", "TERCİHİ ARASINDA", "TERCİHLERİ ARASINDA", "TABLO-1.", "TABLO-2.", "TABLO-3.",
        "ARANAN NİTELİKLER*", "ÖSYM KODU", "T.C. ÖLÇME",
    )) and not re.match(r"^\d{9}\b", s):
        return True
    return False


_ROW_START_RE = re.compile(r"^\s*(\d{9})\s+(\d{4,6})\s+(.*)$")
_ROW_TAIL_RE = re.compile(
    r"\s+(\d{1,4})\s+((?:\d{4}(?:\s+\d{4})*)?)\s*$"
)


def parse_osym_position_table_pages(
    pages: list[str],
    period_code: str,
    education_category: str,
    announcement_id: str,
    source_document_url: str,
    document_revision: str = "1",
) -> tuple[list[ParsedPosition], list[dict], dict]:
    """
    Gerçek TABLO-1 / TABLO-2 / TABLO-3 PDF sayfalarından pozisyon satırlarını çıkarır.
    Çok satırlı sarılmış metinleri birleştirir; belirsiz satırları sessizce atmaz, karantinaya alır.
    """
    if needs_ocr_review(pages):
        return [], [{"reason": "OCR_REQUIRED_SCANNED_PDF", "url": source_document_url}], {
            "total_rows_seen": 0,
            "parsed_verified": 0,
            "quarantined": 1,
            "rejected": 0,
            "vacancy_sum": 0,
        }

    col_bounds = _find_column_bounds(pages)
    parsed: list[ParsedPosition] = []
    quarantined: list[dict] = []
    total_rows_seen = 0
    seen_pref_codes: set[str] = set()

    current_row: dict | None = None

    def flush_row(row: dict | None) -> None:
        nonlocal parsed, quarantined
        if not row:
            return
        pref_code = row["pref_code"]
        raw_joined = " ".join(row["lines"])
        raw_clean = sanitize_text(raw_joined)
        issues: list[str] = []

        if pref_code in seen_pref_codes:
            issues.append("DUPLICATE_PREFERENCE_CODE_IN_TABLE")
        seen_pref_codes.add(pref_code)

        first_line = row["lines"][0]
        kurum_kodu = row["kurum_kodu"]
        institution = ""
        emp_class = None
        title = ""
        province = None
        district = None
        org_class = None
        vacancy: int | None = None
        qcodes: list[str] = []

        # İlk satırdaki gerçek çoklu boşlukla ayrılmış kolon aralıklarını çıkar (başlık hizalama sapmasını sıfırlar)
        spans = [(m.start(), m.end(), m.group(0).strip()) for m in re.finditer(r"\S+(?: \S+)*", first_line)]
        col_texts = [t for _, _, t in spans]
        col_starts = [s for s, _, _ in spans]

        def append_continuations_for_cols(num_main: int) -> None:
            for cont in row["lines"][1:]:
                if _is_header_or_footer(cont):
                    continue
                for cm in re.finditer(r"\S+(?: \S+)*", cont):
                    cx = cm.start()
                    ctext = cm.group(0).strip()
                    if not ctext or ctext == "-":
                        continue
                    # En yakın ana kolon başlangıcını bul (ilk 5 metin kolonu: kurum, istihdam, unvan, il, ilçe)
                    best_idx = min(range(min(num_main, len(col_starts))), key=lambda idx: abs(col_starts[idx] - cx))
                    if abs(col_starts[best_idx] - cx) <= 14:
                        col_texts[best_idx] = sanitize_text(f"{col_texts[best_idx]} {ctext}")

        # Nitelik kodları her zaman ilk satırın sonunda 4 haneli sayılar dizisidir (soldan sağa sıra korunur)
        tail_idx = len(col_texts) - 1
        while tail_idx >= 5 and re.fullmatch(r"\d{4}(?: \d{4})*", col_texts[tail_idx]):
            codes_in_tok = re.findall(r"\b\d{4}\b", col_texts[tail_idx])
            qcodes = codes_in_tok + qcodes
            tail_idx -= 1

        # Bazen "1 2001 6262" gibi adet + nitelikler tek token olur
        if tail_idx >= 5 and re.fullmatch(r"\d{1,4} \d{4}(?: \d{4})*", col_texts[tail_idx]):
            parts = col_texts[tail_idx].split()
            vacancy = int(parts[0])
            qcodes = parts[1:] + qcodes
            tail_idx -= 1

        # Sağdan itibaren ADET sayısını oku (1-4 haneli)
        if vacancy is None and tail_idx >= 5 and re.fullmatch(r"\d{1,4}", col_texts[tail_idx]):
            vacancy = int(col_texts[tail_idx])
            tail_idx -= 1

        # Ana metin kolonlarına sarılmış satırları bağla (kurum=2, istihdam=3, unvan=4, il=5, ilçe=6)
        if len(col_texts) >= 6:
            append_continuations_for_cols(min(7, tail_idx + 1))
            institution = col_texts[2]
            emp_class = col_texts[3] if len(col_texts) > 3 else None
            title = col_texts[4] if len(col_texts) > 4 else ""
            province = col_texts[5] if len(col_texts) > 5 else None
            # İlçe alanı "-" olabilir (örn. ANKARA Merkez)
            if len(col_texts) > 6 and col_texts[6] not in ("MERKEZ", "TAŞRA", "YURTDIŞI", "GİH", "TH", "SH", "YH", "AH", "DH", "EÖH"):
                district = col_texts[6].strip(" -") or None
            for idx in range(5, min(len(col_texts), tail_idx + 1)):
                tok = col_texts[idx].upper()
                if tok in ("MERKEZ", "TAŞRA", "YURTDIŞI"):
                    org_class = tok
        else:
            body = re.sub(r"^\s*\d{9}\s+\d{4,6}\s+", "", raw_clean)
            institution = body[:60].strip()
            title = body[60:110].strip() or "UNKNOWN"
            issues.append("AMBIGUOUS_COLUMN_ALIGNMENT")

        # Yedek nitelik kodu kontrolü: eğer tail boşluksuzsa son satırlardan topla
        if not qcodes:
            m_tail = _ROW_TAIL_RE.search(sanitize_text(first_line))
            if m_tail:
                if vacancy is None:
                    vacancy = int(m_tail.group(1))
                qcodes = re.findall(r"\b\d{4}\b", m_tail.group(2))

        if not institution:
            issues.append("MISSING_INSTITUTION")
        if not title:
            issues.append("MISSING_POSITION_TITLE")
        if vacancy is None or vacancy <= 0:
            issues.append("MISSING_OR_INVALID_VACANCY")
        if not qcodes:
            issues.append("NO_QUALIFICATION_CODES")

        dedup_qcodes = list(dict.fromkeys(qcodes))
        status = "VERIFIED" if not issues else (
            "PARTIALLY_VERIFIED" if set(issues).issubset({"AMBIGUOUS_COLUMN_ALIGNMENT"}) else "REVIEW_REQUIRED"
        )
        pos = ParsedPosition(
            id=f"{period_code}:{pref_code}",
            announcement_id=announcement_id,
            period_code=period_code,
            education_category=education_category,
            preference_code=pref_code,  # baştaki sıfırlar string olarak korunur
            kurum_kodu=kurum_kodu,
            institution_name=institution or "UNKNOWN",
            employment_classification=emp_class,
            position_title=title or "UNKNOWN",
            province=province,
            district=district,
            organization_class=org_class,
            vacancy_count=vacancy,
            qualification_codes=dedup_qcodes,
            source_document_url=source_document_url,
            source_page=row["page"],
            original_row_text=raw_clean,
            document_revision=document_revision,
            extraction_status=status,
            issues=issues,
        )
        if status == "REVIEW_REQUIRED":
            quarantined.append({
                "preference_code": pref_code,
                "page": row["page"],
                "issues": issues,
                "original_row_text": raw_clean[:400],
            })
        parsed.append(pos)

    for page_idx, page_text in enumerate(pages, start=1):
        for raw_line in page_text.splitlines():
            if _is_header_or_footer(raw_line):
                continue
            m = _ROW_START_RE.match(raw_line)
            if m:
                flush_row(current_row)
                total_rows_seen += 1
                current_row = {
                    "pref_code": m.group(1),
                    "kurum_kodu": m.group(2),
                    "page": page_idx,
                    "lines": [raw_line],
                }
            elif current_row is not None:
                # Önceki satırın devamı (çok satırlı hücre / sayfa sonu sarma)
                current_row["lines"].append(raw_line)
            else:
                # Başlıksız/satır başı eşleşmeyen anlamlı satırları karantinada logla
                stripped = raw_line.strip()
                if len(stripped) > 25 and re.search(r"\b\d{4}\b", stripped):
                    quarantined.append({
                        "preference_code": None,
                        "page": page_idx,
                        "issues": ["ORPHAN_LINE_OUTSIDE_ROW"],
                        "original_row_text": sanitize_text(stripped)[:300],
                    })

    flush_row(current_row)

    verified_count = sum(1 for p in parsed if p.extraction_status == "VERIFIED")
    partial_count = sum(1 for p in parsed if p.extraction_status == "PARTIALLY_VERIFIED")
    review_count = sum(1 for p in parsed if p.extraction_status == "REVIEW_REQUIRED")
    vacancy_sum = sum(p.vacancy_count or 0 for p in parsed)

    stats = {
        "total_rows_seen": total_rows_seen,
        "parsed_total": len(parsed),
        "parsed_verified": verified_count,
        "partially_verified": partial_count,
        "quarantined": len(quarantined),
        "review_required_positions": review_count,
        "rejected": 0,
        "vacancy_sum": vacancy_sum,
        "column_bounds_detected": col_bounds is not None,
    }
    return parsed, quarantined, stats


_QCODE_START_RE = re.compile(r"^\s*(\d{4})\s+(.*\S)\s*$")


def parse_qualification_code_pages(
    pages: list[str],
    period_code: str,
    education_category: str,
    source_document_url: str,
    document_version: str = "1",
) -> list[ParsedQualificationCode]:
    """Ortaöğretim (2xxx), Önlisans (3xxx), Lisans (4xxx) ve özel nitelik kodlarını (6xxx/7xxx) çıkarır."""
    results: list[ParsedQualificationCode] = []
    current: dict | None = None

    def flush() -> None:
        if not current:
            return
        desc = sanitize_text(" ".join(current["lines"]))
        if not desc:
            return
        prog_refs = list(dict.fromkeys(re.findall(r"\b\d{4}\b", desc)))
        prog_refs = [c for c in prog_refs if c != current["code"]]
        special_refs = [c for c in prog_refs if c.startswith(("6", "7"))]
        results.append(
            ParsedQualificationCode(
                code=current["code"],
                education_category=education_category,
                title_tr=desc[:96].strip(),
                description_tr=desc,
                referenced_program_codes=prog_refs[:40],
                special_condition_refs=special_refs[:20],
                period_code=period_code,
                source_document_url=source_document_url,
                source_page=current["page"],
                document_version=document_version,
                verification_status="VERIFIED",
            )
        )

    for page_idx, page in enumerate(pages, start=1):
        for line in page.splitlines():
            s = line.strip()
            if not s or _is_header_or_footer(line):
                continue
            m = _QCODE_START_RE.match(line)
            if m and m.group(1)[0] in ("2", "3", "4", "6", "7", "1"):
                flush()
                current = {"code": m.group(1), "page": page_idx, "lines": [m.group(2)]}
            elif current is not None:
                current["lines"].append(s)
    flush()

    # Aynı kod birden fazla yerde geçerse en açıklayıcı metni sakla
    by_code: dict[str, ParsedQualificationCode] = {}
    for item in results:
        prev = by_code.get(item.code)
        if prev is None or len(item.description_tr) > len(prev.description_tr):
            by_code[item.code] = item
    return list(by_code.values())


_PROG_RE = re.compile(r"^\s*(\d{4,6})\s+([A-ZÇĞİÖŞÜa-zçğıöşü].*?)\s*$")


def parse_graduation_program_pages(
    pages: list[str],
    period_code: str,
    education_category: str,
    source_document_url: str,
) -> list[ParsedGraduationProgram]:
    items: list[ParsedGraduationProgram] = []
    seen: set[str] = set()
    for page_idx, page in enumerate(pages, start=1):
        for line in page.splitlines():
            if _is_header_or_footer(line):
                continue
            m = _PROG_RE.match(line)
            if not m:
                continue
            code = m.group(1).strip()
            name = sanitize_text(m.group(2))
            if len(name) < 3 or code in seen:
                continue
            seen.add(code)
            items.append(
                ParsedGraduationProgram(
                    program_code=code,
                    program_name=name,
                    education_category=education_category,
                    period_code=period_code,
                    source_document_url=source_document_url,
                    source_page=page_idx,
                )
            )
    return items


def parse_osym_table_pdf(
    pdf_path: Path,
    period_code: str,
    education_category: str,
    announcement_id: str,
    source_document_url: str,
    document_revision: str = "1",
) -> tuple[list[ParsedPosition], list[dict], dict, int]:
    from .pure_pdf import PurePdfDocument

    pdf_doc = PurePdfDocument(pdf_path)
    actual_pages = pdf_doc.page_count
    # Ghostscript wide layout extracts TABLO-1/2/3 columns reliably when available,
    # while PurePdfDocument provides authoritative page count & per-row page reconciliation.
    gs_pages = extract_pages_with_ghostscript(pdf_path, wide_table=True)
    pages_for_rows = gs_pages if sum(len(p) for p in gs_pages) > 1000 else pdf_doc.extract_pages_text()
    positions, quarantined, stats = parse_osym_position_table_pages(
        pages=pages_for_rows,
        period_code=period_code,
        education_category=education_category,
        announcement_id=announcement_id,
        source_document_url=source_document_url,
        document_revision=document_revision,
    )
    # Cross-check exact page number for every preference code using PurePdfDocument
    pref_to_page: dict[str, int] = {}
    pure_pages = pdf_doc.extract_pages_text()
    for p_idx, p_txt in enumerate(pure_pages, start=1):
        for code in re.findall(r"\b(\d{9})\b", p_txt):
            pref_to_page.setdefault(code, p_idx)
    for pos in positions:
        if pos.preference_code in pref_to_page:
            pos.source_page = pref_to_page[pos.preference_code]
    stats["actual_pdf_page_count"] = actual_pages
    stats["extraction_engine"] = "ghostscript_wide_with_pure_pdf_page_audit" if pages_for_rows is gs_pages else "pure_pdf"
    return positions, quarantined, stats, actual_pages


def parse_qualification_codes_pure_pdf(
    pdf_path: Path,
    period_code: str,
    education_category: str,
    source_document_url: str,
    document_version: str = "1",
) -> tuple[list[ParsedQualificationCode], int]:
    """
    Pure-Python (x, y) koordinat tabanlı nitelik kodu ayrıştırıcı.
    Ghostscript sistem fontu hatalarından etkilenmez; sarılmış satırlarda sıfır taşma hedefler.
    """
    from .pure_pdf import PurePdfDocument

    doc = PurePdfDocument(pdf_path)
    all_pages_frags = doc.extract_pages_fragments()
    actual_page_count = len(all_pages_frags)

    if education_category == "GENEL":
        # Özel koşullar PDF'i: sol sütunda kod, sağında tek/çok satır açıklama
        items: list[ParsedQualificationCode] = []
        by_code: dict[str, ParsedQualificationCode] = {}
        for page_idx, frags in enumerate(all_pages_frags, start=1):
            anchors = sorted(
                [(y, x, t.strip()) for y, x, t in frags if x < 55 and re.fullmatch(r"\d{4}", t.strip())],
                key=lambda a: -a[0],
            )
            for i, (ay, _ax, code) in enumerate(anchors):
                top = (anchors[i - 1][0] + ay) / 2.0 if i > 0 else ay + 10.0
                bot = (ay + anchors[i + 1][0]) / 2.0 if i + 1 < len(anchors) else ay - 22.0
                desc_frags = [
                    (y, x, t.strip())
                    for y, x, t in frags
                    if x >= 55 and bot < y <= top and t.strip() and t.strip().upper() not in ("NİTELİK ADI", "KODU")
                ]
                desc_frags.sort(key=lambda f: (-round(f[0], 0), f[1]))
                desc = sanitize_text(" ".join(t for _, _, t in desc_frags))
                if not desc:
                    continue
                obj = ParsedQualificationCode(
                    code=code,
                    education_category=education_category,
                    title_tr=desc[:96].strip(),
                    description_tr=desc,
                    referenced_program_codes=[],
                    special_condition_refs=[code],
                    period_code=period_code,
                    source_document_url=source_document_url,
                    source_page=page_idx,
                    document_version=document_version,
                    verification_status="VERIFIED",
                )
                prev = by_code.get(code)
                if prev is None or len(obj.description_tr) > len(prev.description_tr):
                    by_code[code] = obj
        items = list(by_code.values())
        return items, actual_page_count

    # Sütun sınırları: ORTAOGRETIM (Alan Kodu ~400), ONLISANS (prog >= 206), LISANS (prog >= 232)
    desc_max_x = 392.0 if education_category == "ORTAOGRETIM" else (206.0 if education_category == "ONLISANS" else 232.0)

    by_code: dict[str, ParsedQualificationCode] = {}
    for page_idx, frags in enumerate(all_pages_frags, start=1):
        anchors = sorted(
            [(y, x, t.strip()) for y, x, t in frags if x < 58 and re.fullmatch(r"\d{4}", t.strip())],
            key=lambda a: -a[0],
        )
        if not anchors:
            continue

        # Tüm açıklama satırlarını (y, text) olarak grupla ve "olmak." ile biten bloklara ayır
        def _tr_fold(s: str) -> str:
            return s.replace("İ", "i").replace("I", "ı").lower()

        raw_desc_frags = []
        for y, x, t in frags:
            ts = t.strip()
            if not ts:
                continue
            if 55.0 <= x < desc_max_x:
                fl = _tr_fold(ts)
                if any(h in fl for h in ("öğrenim koşulu", "öğrenim koşulları", "nitelik kodları", "mezunları için aranan", "mezuniyet alanı")):
                    continue
                if re.fullmatch(r"\d+\s*/\s*\d+", ts) or re.fullmatch(r"\d+", ts):
                    continue
                raw_desc_frags.append((y, x, ts))

        raw_desc_frags.sort(key=lambda f: (-f[0], f[1]))
        desc_lines: list[tuple[float, str]] = []
        for y, _x, ts in raw_desc_frags:
            if desc_lines and abs(desc_lines[-1][0] - y) <= 2.4:
                desc_lines[-1] = (desc_lines[-1][0], f"{desc_lines[-1][1]} {ts}")
            else:
                desc_lines.append((y, ts))

        # Cümle sonu ("olmak." / "bulunmak.") ve büyük y boşluğu ile satır blokları oluştur
        blocks: list[dict] = []
        cur_lines: list[tuple[float, str]] = []
        for y, txt in desc_lines:
            cur_lines.append((y, txt))
            if re.search(r"(olmak|bulunmak|bitirmek|mezunu|almış olmak)\.\s*$", txt, re.I):
                blocks.append({
                    "top": cur_lines[0][0],
                    "bot": cur_lines[-1][0],
                    "mid": (cur_lines[0][0] + cur_lines[-1][0]) / 2.0,
                    "text": sanitize_text(" ".join(t for _, t in cur_lines)),
                })
                cur_lines = []
        if cur_lines:
            blocks.append({
                "top": cur_lines[0][0],
                "bot": cur_lines[-1][0],
                "mid": (cur_lines[0][0] + cur_lines[-1][0]) / 2.0,
                "text": sanitize_text(" ".join(t for _, t in cur_lines)),
            })

        # Her 4 haneli kod ankörünü en yakın blokla eşle (sıfır komşu taşması)
        used_blocks: set[int] = set()
        anchor_bands: list[tuple[str, float, float, str]] = []
        for ay, _ax, code in anchors:
            # İçinde y bulunan blok tercih edilir, yoksa en yakın merkezli blok
            containing = [idx for idx, b in enumerate(blocks) if (b["bot"] - 3.0) <= ay <= (b["top"] + 3.0)]
            if containing:
                best_idx = min(containing, key=lambda idx: abs(blocks[idx]["mid"] - ay))
            elif blocks:
                best_idx = min(range(len(blocks)), key=lambda idx: abs(blocks[idx]["mid"] - ay))
                if abs(blocks[best_idx]["mid"] - ay) > 40.0:
                    continue
            else:
                continue
            b = blocks[best_idx]
            used_blocks.add(best_idx)
            anchor_bands.append((code, b["top"] + 4.0, b["bot"] - 4.0, b["text"]))

        # Mezuniyet alan kodu sütunundan o kodun program numaralarını topla
        for code, band_top, band_bot, desc_text in anchor_bands:
            desc_text = re.sub(
                r"^(?:Ortaöğretim|Ön\s*Lisans|Lisans)\s+Nitelik\s+Kodları\s+",
                "",
                desc_text,
                flags=re.I,
            ).strip()
            prog_codes: list[str] = []
            for y, x, t in frags:
                if x >= desc_max_x and band_bot <= y <= band_top:
                    for pc in re.findall(r"\b\d{4}\b", t):
                        if pc != code and pc not in prog_codes:
                            prog_codes.append(pc)
            if education_category == "ORTAOGRETIM":
                prog_codes = prog_codes[:2]
            prev = by_code.get(code)
            if prev is None:
                by_code[code] = ParsedQualificationCode(
                    code=code,
                    education_category=education_category,
                    title_tr=desc_text[:96].strip(),
                    description_tr=desc_text,
                    referenced_program_codes=list(dict.fromkeys(prog_codes))[:60],
                    special_condition_refs=[],
                    period_code=period_code,
                    source_document_url=source_document_url,
                    source_page=page_idx,
                    document_version=document_version,
                    verification_status="VERIFIED",
                )
            else:
                # Aynı kod birden fazla satırda (ör. ortaöğretim alan/dal tablosu) geçerse program kodlarını birleştir
                merged_progs = list(dict.fromkeys(prev.referenced_program_codes + prog_codes))[:60]
                prev.referenced_program_codes = merged_progs

    return list(by_code.values()), actual_page_count


def parse_graduation_programs_pure_pdf(
    pdf_path: Path,
    period_code: str,
    education_category: str,
    source_document_url: str,
) -> tuple[list[ParsedGraduationProgram], int]:
    """
    Koordinat tabanlı mezuniyet alan/program/dal ayrıştırıcısı.
    Lisans PDF'inde bitişik '1472ABAZA...' gibi metin akışlarını (x, y) parçalarıyla hatasız ayırır.
    """
    from .pure_pdf import PurePdfDocument

    doc = PurePdfDocument(pdf_path)
    all_pages_frags = doc.extract_pages_fragments()
    items: list[ParsedGraduationProgram] = []
    seen_codes: set[str] = set()

    for page_idx, frags in enumerate(all_pages_frags, start=1):
        # Satırları y koordinatına göre grupla (tolerans 2.2 pt)
        sorted_frags = sorted(
            [(y, x, t.strip()) for y, x, t in frags if t.strip()],
            key=lambda f: (-f[0], f[1]),
        )
        rows: list[list[tuple[float, float, str]]] = []
        for frag in sorted_frags:
            if rows and abs(rows[-1][0][0] - frag[0]) <= 2.2:
                rows[-1].append(frag)
            else:
                rows.append([frag])

        last_item: ParsedGraduationProgram | None = None
        for row in rows:
            row.sort(key=lambda f: f[1])
            joined_upper = " ".join(t for _, _, t in row).upper()
            if any(h in joined_upper for h in ("ALAN KOD", "MEZUN OLUNAN")) or joined_upper in ("KOD AD", "KOD"):
                continue
            if re.fullmatch(r"\d+\s*/\s*\d+", joined_upper) or re.fullmatch(r"\d+", joined_upper):
                continue

            if education_category == "ORTAOGRETIM":
                alan_kodu = next((t for _, x, t in row if x < 52.0 and re.fullmatch(r"\d{4,6}", t)), None)
                if not alan_kodu:
                    continue
                alan_adi = sanitize_text(" ".join(t for _, x, t in row if 52.0 <= x < 290.0))
                dal_kodu = next((t for _, x, t in row if 290.0 <= x < 322.0 and (re.fullmatch(r"\d{1,4}", t) or t == "-")), "-")
                dal_adi = sanitize_text(" ".join(t for _, x, t in row if x >= 322.0))
                code_key = alan_kodu if dal_kodu == "-" else f"{alan_kodu}-{dal_kodu}"
                if code_key in seen_codes or not alan_adi:
                    continue
                prog_name = alan_adi if dal_kodu == "-" or not dal_adi or dal_adi.upper() == "DALI YOK" else f"{alan_adi} / {dal_adi}"
                seen_codes.add(code_key)
                last_item = ParsedGraduationProgram(
                    program_code=code_key,
                    program_name=prog_name,
                    education_category=education_category,
                    period_code=period_code,
                    source_document_url=source_document_url,
                    source_page=page_idx,
                )
                items.append(last_item)
            else:
                code_frag = next(((x, t) for _, x, t in row if x < 72.0 and re.fullmatch(r"\d{4,6}", t)), None)
                if code_frag:
                    cx, code_val = code_frag
                    name = sanitize_text(" ".join(t for _, x, t in row if x > cx + 2.0))
                    if len(name) >= 2 and code_val not in seen_codes:
                        seen_codes.add(code_val)
                        last_item = ParsedGraduationProgram(
                            program_code=code_val,
                            program_name=name,
                            education_category=education_category,
                            period_code=period_code,
                            source_document_url=source_document_url,
                            source_page=page_idx,
                        )
                        items.append(last_item)
                elif last_item is not None and row and row[0][1] >= 62.0:
                    cont = sanitize_text(" ".join(t for _, _, t in row))
                    if cont and len(cont) < 120 and not re.match(r"^\d{1,3}$", cont):
                        last_item.program_name = sanitize_text(f"{last_item.program_name} {cont}")

    return items, len(all_pages_frags)


_TR_MONTHS = {
    "ocak": 1, "şubat": 2, "subat": 2, "mart": 3, "nisan": 4,
    "mayıs": 5, "mayis": 5, "haziran": 6, "temmuz": 7, "ağustos": 8,
    "agustos": 8, "eylül": 9, "eylul": 9, "ekim": 10, "kasım": 11,
    "kasim": 11, "aralık": 12, "aralik": 12,
}


def parse_general_guide_pure_pdf(
    pdf_path: Path,
    period_code: str,
    source_document_url: str,
) -> dict:
    """
    18 sayfalık resmî Genel Bilgiler PDF'ini ayrıştırır:
    - Başvuru tarihleri (Europe/Istanbul ISO)
    - Sınav tarihleri ve KPSS puan türleri (KPSSP94 / KPSSP93 / KPSSP3)
    - AND / OR / özel koşul / mezuniyet zamanı / 3001-9006 resmî kanıt maddeleri
    """
    from .pure_pdf import PurePdfDocument

    doc = PurePdfDocument(pdf_path)
    pages = doc.extract_pages_text()
    full_joined = "\n".join(f"[[PAGE:{i}]]\n{p}" for i, p in enumerate(pages, start=1))
    # Fix PDF kerning splits like "20 26", "202 6", or "17 -24 Aralık 202 6"
    def norm(s: str) -> str:
        s = re.sub(r"(\d)\s+(\d)", r"\1\2", s)
        s = re.sub(r"(\d)\s+(\d)", r"\1\2", s)
        s = re.sub(r"(\d)\s*-\s*(\d)", r"\1-\2", s)
        s = re.sub(r"(\d)\s*\.\s*(\d)", r"\1.\2", s)
        s = re.sub(r"\s+", " ", s)
        return s.strip()

    app_start_iso = None
    app_deadline_iso = None
    deadline_evidence = None
    for idx, ptxt in enumerate(pages, start=1):
        np = norm(ptxt)
        m_range = re.search(
            r"tercihlerini\s+(\d{1,2})-(\d{1,2})\s+([A-Za-zÇĞİÖŞÜçğıöşü]+)\s+(20\d{2})\s+tarihleri\s+arasında",
            np, re.I,
        )
        if m_range:
            d1, d2, mon_s, yr_s = int(m_range.group(1)), int(m_range.group(2)), m_range.group(3).lower(), int(m_range.group(4))
            mon = _TR_MONTHS.get(mon_s)
            if mon:
                app_start_iso = f"{yr_s:04d}-{mon:02d}-{d1:02d}T00:00:00+03:00"
                m_time = re.search(r"saat\s+(\d{2})\.(\d{2})", np, re.I)
                hh, mm = (int(m_time.group(1)), int(m_time.group(2))) if m_time else (23, 59)
                app_deadline_iso = f"{yr_s:04d}-{mon:02d}-{d2:02d}T{hh:02d}:{mm:02d}:59+03:00"
                deadline_evidence = {"page": idx, "excerpt": m_range.group(0)}
                break

    rules: list[dict] = []
    rule_patterns = [
        ("EXAM_YEAR_AND_SCORE_TYPES", "1.3-1.4", r"1\.3\s+Adayların.*?1\.4\s+Yerleştirme.*?kullanılacaktır\.", "EXAM_REQUIREMENT"),
        ("GRADUATION_DATE_REQUIREMENT", "2", r"2\.\s*TERCİHLERİN\s+YAPILMASI.*?yapılmayacaktır\.", "EDUCATION_TIMING"),
        ("DOCUMENT_VS_DIPLOMA_TIMING", "3.1", r"3\.1\.\s*Adayların,\s*diploma.*?gerekmektedir\.", "DOCUMENT_TIMING"),
        ("MANDATORY_ALL_SPECIAL_CONDITIONS_AND", "3.2", r"3\.2\.\s*Adayların\s+öncelikle.*?okuyunuz\.", "AND_ALL_SPECIAL_CONDITIONS"),
        ("ALTERNATIVE_EDUCATION_OR", "3.3", r"3\.3\.\s*Adayların\s+tercih\s+edecekleri.*?yeterlidir\.", "OR_ALTERNATIVE_GRADUATION"),
        ("ASSOCIATE_3001_9006_RULE", "3.4", r"3\.4\.\s*Herha\s*ngi\s+bir\s+lisans.*?yapılmayacaktır", "CODE_3001_RESTRICTION"),
        ("VOCATIONAL_CERTIFICATE_EXEMPTION", "3.5", r"3\.5\.\s*Tercih\s+edilecek.*?değildir\.", "CERTIFICATE_EXEMPTION"),
        ("YDS_EQUIVALENCE_RULE", "3.6", r"3\.6\.\s*Başvuru\s+şartları.*?ulaşılabilir\.", "LANGUAGE_EQUIVALENCE"),
        ("GENERAL_CITIZENSHIP_AND_AGE", "1.a-1.b", r"a\)\s*Türk\s+vatandaşı.*?18\s+yaşını\s+tamamlamış\s+olmak\.", "GENERAL_REQUIREMENT"),
    ]
    for rule_id, clause, pat, logic_type in rule_patterns:
        found = False
        for idx, ptxt in enumerate(pages, start=1):
            np = norm(ptxt)
            m = re.search(pat, np, re.I)
            if m:
                rules.append({
                    "rule_id": rule_id,
                    "period_code": period_code,
                    "clause": clause,
                    "logic_type": logic_type,
                    "source_document_url": source_document_url,
                    "source_page": idx,
                    "verbatim_excerpt": m.group(0)[:600],
                })
                found = True
                break
        if not found and rule_id == "EXAM_YEAR_AND_SCORE_TYPES":
            for idx, ptxt in enumerate(pages, start=1):
                np = norm(ptxt)
                if "KPSSP94" in np and "KPSSP93" in np and "KPSSP3" in np:
                    rules.append({
                        "rule_id": rule_id,
                        "period_code": period_code,
                        "clause": clause,
                        "logic_type": logic_type,
                        "source_document_url": source_document_url,
                        "source_page": idx,
                        "verbatim_excerpt": np[:500],
                    })
                    break

    return {
        "period_code": period_code,
        "page_count": len(pages),
        "total_chars": sum(len(p) for p in pages),
        "application_start_iso": app_start_iso,
        "application_deadline_iso": app_deadline_iso,
        "deadline_evidence": deadline_evidence,
        "score_types": {
            "ORTAOGRETIM": "KPSSP94",
            "ONLISANS": "KPSSP93",
            "LISANS": "KPSSP3",
        },
        "qualification_logic_evidence": rules,
    }

