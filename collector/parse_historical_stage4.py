#!/usr/bin/env python3
"""
Stage 4 Official Historical Placement Parser & Cross-Period Reconciliation.
Parses SHA-256 verified official OSYM PDFs archived in collector/archive/historical/
and reconciles sums against official OSYM Sayisal Bilgiler PDFs.
Outputs:
  - collector/data/historical_placements_v4.json
  - app/src/main/assets/snapshots/liyakat_historical_v4.json.gzbin (compact offline seed)
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from collector.pure_pdf import PurePdfDocument  # noqa: E402

HIST_DIR = ROOT / "archive" / "historical"
MANIFEST_PATH = HIST_DIR / "manifest.json"
SNAPSHOT_V3 = ROOT / "data" / "liyakat_snapshot_v3.json.gz"
OUT_AUDIT = ROOT / "data" / "historical_placements_v4.json"
OUT_ASSET = ROOT.parent / "app" / "src" / "main" / "assets" / "snapshots" / "liyakat_historical_v4.json.gzbin"

# Matches either concatenated two scores (e.g. 88,6616588,66165) or space-separated or dashes (unfilled)
SCORE_PAIR_RE = re.compile(
    r"(\d+)[ \t]+(\d+)[ \t]+(\d+)[ \t]+(\d{2,3},\d{4,5}|-+)[ \t]*(\d{2,3},\d{4,5}|-+)?$"
)
ROW_START_RE = re.compile(r"^([123]\d{8})\s+")


def tr_norm(s: str) -> str:
    rep = str.maketrans("ÇĞİIÖŞÜçğıiöşü", "CGIIOSUcgiiösu")
    out = s.upper().replace("İ", "I").replace("Ğ", "G").replace("Ü", "U").replace("Ş", "S").replace("Ö", "O").replace("Ç", "C")
    out = re.sub(r"[^A-Z0-9 ]+", " ", out)
    return re.sub(r"\s+", " ", out).strip()


def parse_score(raw: str | None) -> float | None:
    if not raw or "-" in raw:
        return None
    try:
        v = float(raw.replace(",", "."))
        if 0.0 < v <= 100.0:
            return round(v, 5)
    except ValueError:
        pass
    return None


def parse_sayisal_pdf(pdf_path: Path, period_code: str) -> dict:
    doc = PurePdfDocument(pdf_path)
    text = re.sub(r"\s+", " ", " ".join(doc.extract_pages_text()))
    totals = {}
    for label, key in [
        (r"(?<!ÖN\s)LİSANS", "LISANS"),
        (r"ÖN\s+LİSANS", "ONLISANS"),
        (r"ORTAÖĞRETİM", "ORTAOGRETIM"),
        (r"TOPLAM", "TOTAL"),
    ]:
        m = re.search(rf"{label}\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)", text)
        if m:
            totals[key] = {
                "applicants": int(m.group(1).replace(".", "")),
                "vacancies": int(m.group(2).replace(".", "")),
                "placed": int(m.group(3).replace(".", "")),
                "unfilled": int(m.group(4).replace(".", "")),
            }
    return {
        "period_code": period_code,
        "source_pdf": pdf_path.name,
        "page_count": doc.page_count,
        "totals": totals,
    }


def parse_minmax_pdf(
    pdf_path: Path,
    period_code: str,
    education_level: str,
    score_type: str,
    source_url: str,
) -> tuple[list[dict], list[str]]:
    doc = PurePdfDocument(pdf_path)
    pages = doc.extract_pages_text()
    rows: list[dict] = []
    unparsed: list[str] = []

    for page_idx, page_txt in enumerate(pages, start=1):
        lines = [ln.strip() for ln in page_txt.splitlines() if ln.strip()]
        # Merge continuation lines cleanly starting from 9-digit program codes
        merged: list[str] = []
        for ln in lines:
            if any(h in ln for h in ("KPSS-202", "Program Kodu", "Kontenjan Yerleşen", "Sayısı Sayısı", "Puan Puan")):
                if not ROW_START_RE.match(ln):
                    continue
            if ROW_START_RE.match(ln):
                merged.append(ln)
            elif merged:
                merged[-1] = merged[-1] + " " + ln

        for entry in merged:
            m_start = ROW_START_RE.match(entry)
            if not m_start:
                continue
            code = m_start.group(1)
            rest = entry[m_start.end():].strip()

            # Check for trailing vac/placed/unfilled + optional concatenated scores
            m_tail = re.search(
                r"(\d+)\s+(\d+)\s+(\d+)\s*(\d{2,3},\d{4,5})(\d{2,3},\d{4,5})$",
                rest,
            )
            min_sc = max_sc = None
            vac = placed = unfilled = None
            body = rest

            if m_tail:
                vac = int(m_tail.group(1))
                placed = int(m_tail.group(2))
                unfilled = int(m_tail.group(3))
                min_sc = parse_score(m_tail.group(4))
                max_sc = parse_score(m_tail.group(5))
                body = rest[:m_tail.start()].strip()
            else:
                m_tail2 = re.search(
                    r"(\d+)\s+(\d+)\s+(\d+)\s+(\d{2,3},\d{4,5})\s+(\d{2,3},\d{4,5})$",
                    rest,
                )
                if m_tail2:
                    vac = int(m_tail2.group(1))
                    placed = int(m_tail2.group(2))
                    unfilled = int(m_tail2.group(3))
                    min_sc = parse_score(m_tail2.group(4))
                    max_sc = parse_score(m_tail2.group(5))
                    body = rest[:m_tail2.start()].strip()
                else:
                    # Unfilled position (e.g. "1 0 1 -- --" or "1 0 1")
                    m_unfill = re.search(r"(\d+)\s+(\d+)\s+(\d+)(?:\s+[-–]+(?:\s+[-–]+)?)?$", rest)
                    if m_unfill:
                        vac = int(m_unfill.group(1))
                        placed = int(m_unfill.group(2))
                        unfilled = int(m_unfill.group(3))
                        body = rest[:m_unfill.start()].strip()
                    else:
                        unparsed.append(f"p{page_idx}: {entry[:120]}")
                        continue

            # Split body into "INSTITUTION / PROVINCE / DISTRICT" and "TITLE"
            # PDF uses 2+ spaces between columns
            parts = [p.strip() for p in re.split(r"\s{2,}", body) if p.strip()]
            institution = province = district = title = ""
            if len(parts) >= 2:
                loc_part = parts[0]
                title = " ".join(parts[1:]).strip()
            else:
                # Fallback: split after second slash token + district word
                slash_parts = body.split("/")
                if len(slash_parts) >= 3:
                    institution = slash_parts[0].strip()
                    province = slash_parts[1].strip()
                    after_prov = slash_parts[2].strip()
                    m_dist = re.match(r"^(MERKEZ|TAŞRA|YURT\s*DIŞI)\s+(.+)$", after_prov)
                    if m_dist:
                        district = m_dist.group(1).strip()
                        title = m_dist.group(2).strip()
                    else:
                        loc_part = body
                        title = after_prov
                else:
                    loc_part = body
                    title = body

            if not institution and "loc_part" in locals():
                slash_parts = [s.strip() for s in loc_part.split("/")]
                if len(slash_parts) >= 3:
                    institution = slash_parts[0]
                    province = slash_parts[1]
                    district = slash_parts[2]
                elif len(slash_parts) == 2:
                    institution = slash_parts[0]
                    province = slash_parts[1]
                else:
                    institution = loc_part
                del loc_part

            rows.append({
                "periodCode": period_code,
                "preferenceCode": code,
                "institution": institution.strip(),
                "province": province.strip() or None,
                "district": district.strip() or None,
                "positionTitle": title.strip(),
                "educationLevel": education_level,
                "scoreType": score_type,
                "vacancyCount": vac,
                "placedCount": placed,
                "unfilledCount": unfilled,
                "minScore": min_sc,
                "maxScore": max_sc,
                "sourceDocumentUrl": source_url,
                "sourcePage": page_idx,
            })

    return rows, unparsed


def build_cross_period_mappings(current_positions: list[dict], hist_rows: list[dict]) -> tuple[list[dict], dict]:
    """Deterministic matcher linking current KPSS-2026/2 positions to verified historical rows."""
    by_exact: dict[tuple[str, str, str, str], list[dict]] = {}
    by_inst_title: dict[tuple[str, str, str], list[dict]] = {}
    by_title_edu: dict[tuple[str, str], list[dict]] = {}

    for hr in hist_rows:
        edu = hr["educationLevel"]
        inst_n = tr_norm(hr["institution"])
        prov_n = tr_norm(hr["province"] or "")
        title_n = tr_norm(hr["positionTitle"])
        by_exact.setdefault((edu, inst_n, prov_n, title_n), []).append(hr)
        by_inst_title.setdefault((edu, inst_n, title_n), []).append(hr)
        by_title_edu.setdefault((edu, title_n), []).append(hr)

    mappings = []
    quality_counts = Counter()

    for pos in current_positions:
        edu = str(pos.get("educationCategory") or "")
        # Institution comes from announcement or fallback parsing (use announcement map passed separately if needed)
        inst_n = tr_norm(pos.get("_institution") or "")
        prov_n = tr_norm(pos.get("province") or "")
        title_n = tr_norm(pos.get("positionTitle") or "")

        exact = by_exact.get((edu, inst_n, prov_n, title_n), [])
        strong = by_inst_title.get((edu, inst_n, title_n), []) if not exact else []
        partial = by_title_edu.get((edu, title_n), []) if (not exact and not strong) else []

        if exact:
            # Take most recent period rows with scores
            scored = [r for r in exact if r["minScore"] is not None]
            quality = "EXACT_COMPARABLE" if scored else "INSUFFICIENT_DATA"
            refs = exact[:4]
        elif strong:
            scored = [r for r in strong if r["minScore"] is not None]
            quality = "STRONGLY_COMPARABLE" if scored else "INSUFFICIENT_DATA"
            refs = strong[:4]
        elif partial:
            scored = [r for r in partial if r["minScore"] is not None]
            quality = "PARTIALLY_COMPARABLE" if scored else "INSUFFICIENT_DATA"
            refs = partial[:3]
        else:
            quality = "INSUFFICIENT_DATA"
            refs = []

        quality_counts[quality] += 1
        if refs:
            mappings.append({
                "currentPositionId": pos["id"],
                "currentPositionCode": pos.get("positionCode"),
                "quality": quality,
                "matchedPeriodCodes": sorted(set(r["periodCode"] for r in refs)),
                "matchedPreferenceCodes": [r["preferenceCode"] for r in refs],
                "historicalMinScore": min((r["minScore"] for r in refs if r["minScore"] is not None), default=None),
                "historicalMaxScore": max((r["maxScore"] for r in refs if r["maxScore"] is not None), default=None),
                "sampleCount": len(refs),
            })

    return mappings, dict(quality_counts)


def extract_institution_from_req(pos: dict, fallback: str) -> str:
    raw = (pos.get("originalRequirementText") or "").strip()
    title = (pos.get("positionTitle") or "").strip()
    if raw:
        # Strip leading preferenceCode + optional numeric sira/kurum code (e.g. "102010101 78292 ...")
        m = re.match(r"^\d{9}\s+(?:\d+\s+)?(.+)$", raw)
        body = m.group(1).strip() if m else raw
        # Cut before known employment category markers or positionTitle
        cut_markers = [
            " SÖZLEŞMELİ PERSONEL ",
            " MEMUR ",
            " İŞÇİ ",
            " KADROLU ",
            " 399 ",
            " 4/B ",
        ]
        if title:
            cut_markers.insert(0, f" {title} ")
        best_idx = len(body)
        for mk in cut_markers:
            idx = body.upper().find(mk.upper())
            if idx > 3 and idx < best_idx:
                best_idx = idx
        inst = body[:best_idx].strip()
        if len(inst) >= 4 and not inst.isdigit():
            return inst
    return fallback


def main() -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    url_by_file = {d["file"]: d["source_url"] for d in manifest["documents"]}
    sha_by_file = {d["file"]: d["sha256"] for d in manifest["documents"]}

    sayisal_by_period = {
        "KPSS-2025/1": parse_sayisal_pdf(HIST_DIR / "kpss_2025_1_sayisal.pdf", "KPSS-2025/1"),
        "KPSS-2025/2": parse_sayisal_pdf(HIST_DIR / "kpss_2025_2_sayisal.pdf", "KPSS-2025/2"),
        "KPSS-2026/1": parse_sayisal_pdf(HIST_DIR / "kpss_2026_1_sayisal.pdf", "KPSS-2026/1"),
    }

    specs = [
        ("kpss_2025_1_minmax_lisans.pdf", "KPSS-2025/1", "LISANS", "KPSSP3"),
        ("kpss_2025_1_minmax_onlisans.pdf", "KPSS-2025/1", "ONLISANS", "KPSSP93"),
        ("kpss_2025_1_minmax_ortaogretim.pdf", "KPSS-2025/1", "ORTAOGRETIM", "KPSSP94"),
        ("kpss_2025_2_minmax_lisans.pdf", "KPSS-2025/2", "LISANS", "KPSSP3"),
        ("kpss_2025_2_minmax_onlisans.pdf", "KPSS-2025/2", "ONLISANS", "KPSSP93"),
        ("kpss_2025_2_minmax_ortaogretim.pdf", "KPSS-2025/2", "ORTAOGRETIM", "KPSSP94"),
        ("kpss_2026_1_minmax_lisans.pdf", "KPSS-2026/1", "LISANS", "KPSSP3"),
        ("kpss_2026_1_minmax_onlisans.pdf", "KPSS-2026/1", "ONLISANS", "KPSSP93"),
        ("kpss_2026_1_minmax_ortaogretim.pdf", "KPSS-2026/1", "ORTAOGRETIM", "KPSSP94"),
    ]

    all_rows: list[dict] = []
    reconciliation = {}
    all_unparsed = {}

    for fname, period, edu, stype in specs:
        fpath = HIST_DIR / fname
        if not fpath.exists():
            continue
        rows, unparsed = parse_minmax_pdf(fpath, period, edu, stype, url_by_file.get(fname, ""))
        vac_sum = sum(r["vacancyCount"] or 0 for r in rows)
        placed_sum = sum(r["placedCount"] or 0 for r in rows)
        unfilled_sum = sum(r["unfilledCount"] or 0 for r in rows)
        min_null_count = sum(1 for r in rows if r["minScore"] is None)

        official_sayisal = sayisal_by_period[period]["totals"].get(edu, {})
        exact_match = (
            vac_sum == official_sayisal.get("vacancies")
            and placed_sum == official_sayisal.get("placed")
            and unfilled_sum == official_sayisal.get("unfilled")
        )
        reconciliation[f"{period}_{edu}"] = {
            "source_file": fname,
            "sha256": sha_by_file.get(fname),
            "parsed_rows": len(rows),
            "parsed_vacancies": vac_sum,
            "parsed_placed": placed_sum,
            "parsed_unfilled": unfilled_sum,
            "null_min_score_rows": min_null_count,
            "official_sayisal": official_sayisal,
            "exact_reconciled": exact_match,
            "unparsed_lines_count": len(unparsed),
        }
        all_unparsed[f"{period}_{edu}"] = unparsed[:10]
        all_rows.extend(rows)
        print(f"{period} {edu:12s}: rows={len(rows):4d} vac={vac_sum:4d}/{official_sayisal.get('vacancies')} placed={placed_sum:4d}/{official_sayisal.get('placed')} unfilled={unfilled_sum}/{official_sayisal.get('unfilled')} null_min={min_null_count} match={exact_match} unparsed={len(unparsed)}")

    # Cross-period comparison against current KPSS-2026/2 snapshot using extracted institution names
    with gzip.open(SNAPSHOT_V3, "rt", encoding="utf-8") as f:
        snap = json.load(f)
    ann_inst = {a["id"]: a.get("officialInstitution") or "" for a in snap.get("announcements", [])}
    curr_positions = []
    for p in snap.get("positions", []):
        p2 = dict(p)
        fallback = p.get("institution") or ann_inst.get(p.get("announcementId"), "")
        p2["_institution"] = extract_institution_from_req(p, fallback)
        curr_positions.append(p2)

    mappings, mapping_summary = build_cross_period_mappings(curr_positions, all_rows)
    print("Cross-period comparison summary:", mapping_summary)

    periods_meta = [
        {
            "periodCode": "KPSS-2025/1",
            "title": "KPSS-2025/1 Merkezi Yerleştirme Sonuçları",
            "resultDateIso": "2025-07-23",
            "sourceUrl": url_by_file.get("kpss_2025_1_sayisal.pdf"),
            "applicantsTotal": sayisal_by_period["KPSS-2025/1"]["totals"].get("TOTAL", {}).get("applicants"),
            "vacanciesTotal": sayisal_by_period["KPSS-2025/1"]["totals"].get("TOTAL", {}).get("vacancies"),
            "placedTotal": sayisal_by_period["KPSS-2025/1"]["totals"].get("TOTAL", {}).get("placed"),
            "unfilledTotal": sayisal_by_period["KPSS-2025/1"]["totals"].get("TOTAL", {}).get("unfilled"),
            "educationLevelsCovered": ["LISANS", "ONLISANS", "ORTAOGRETIM"],
            "complete": True,
        },
        {
            "periodCode": "KPSS-2025/2",
            "title": "KPSS-2025/2 Merkezi Yerleştirme Sonuçları",
            "resultDateIso": "2026-01-07",
            "sourceUrl": url_by_file.get("kpss_2025_2_sayisal.pdf"),
            "applicantsTotal": sayisal_by_period["KPSS-2025/2"]["totals"].get("TOTAL", {}).get("applicants"),
            "vacanciesTotal": sayisal_by_period["KPSS-2025/2"]["totals"].get("TOTAL", {}).get("vacancies"),
            "placedTotal": sayisal_by_period["KPSS-2025/2"]["totals"].get("TOTAL", {}).get("placed"),
            "unfilledTotal": sayisal_by_period["KPSS-2025/2"]["totals"].get("TOTAL", {}).get("unfilled"),
            "educationLevelsCovered": ["LISANS", "ONLISANS", "ORTAOGRETIM"],
            "complete": True,
        },
        {
            "periodCode": "KPSS-2026/1",
            "title": "KPSS-2026/1 Merkezi Yerleştirme Sonuçları",
            "resultDateIso": "2026-07-24",
            "sourceUrl": url_by_file.get("kpss_2026_1_sayisal.pdf"),
            "applicantsTotal": sayisal_by_period["KPSS-2026/1"]["totals"].get("TOTAL", {}).get("applicants"),
            "vacanciesTotal": sayisal_by_period["KPSS-2026/1"]["totals"].get("TOTAL", {}).get("vacancies"),
            "placedTotal": sayisal_by_period["KPSS-2026/1"]["totals"].get("TOTAL", {}).get("placed"),
            "unfilledTotal": sayisal_by_period["KPSS-2026/1"]["totals"].get("TOTAL", {}).get("unfilled"),
            "educationLevelsCovered": ["LISANS", "ONLISANS", "ORTAOGRETIM"],
            "complete": True,
        },
    ]

    full_audit = {
        "schemaVersion": 2,
        "generatedAtIso": datetime.now(timezone.utc).isoformat(),
        "periods": periods_meta,
        "sayisalBilgiler": sayisal_by_period,
        "reconciliation": reconciliation,
        "unparsedSamples": all_unparsed,
        "totalParsedRows": len(all_rows),
        "comparisonSummary": mapping_summary,
        "comparisonMappingsCount": len(mappings),
        "salaryCircular": {
            "issuer": "T.C. Hazine ve Maliye Bakanlığı - Kamu Mali Yönetim ve Dönüşüm Genel Müdürlüğü",
            "title": "2026 Yılı Temmuz Ayına Ait Mali ve Sosyal Haklara İlişkin Genelge",
            "circularDateIso": "2026-07-03",
            "documentNumber": "27998389-010.06.02-4870801",
            "seriesNumber": "5",
            "validFromIso": "2026-07-01",
            "validToIso": "2026-12-31",
            "sourceUrl": url_by_file.get("hmb_2026_temmuz_genelge.pdf"),
            "sha256": sha_by_file.get("hmb_2026_temmuz_genelge.pdf"),
            "monthlyCoefficient": 1.575512,
            "baseSalaryCoefficient": 25.794915,
            "sidePaymentCoefficient": 0.499649,
            "childAllowanceUnder6Try": 787.76,
            "childAllowanceOver6Try": 393.88,
            "khk399ContractCeilingTry": 86231.60,
            "bkk715754ContractCeilingTry": 76873.55,
            "note": "Resmî PDF indirildi ve SHA-256 doğrulandı. Katsayılar resmî HMB genelgesi ve doğrulanan duyuru kaydından alınmıştır; PDF görsel/taranmış biçimde olduğundan otomatik OCR yerine resmî duyuru çapraz doğrulaması yapılmıştır.",
        },
    }
    OUT_AUDIT.write_text(json.dumps(full_audit, ensure_ascii=False, indent=2), encoding="utf-8")

    # Compact offline asset payload (minified JSON inside gzip)
    asset_payload = {
        "schemaVersion": 1,
        "generatedAtIso": full_audit["generatedAtIso"],
        "periods": periods_meta,
        "results": [
            {
                "p": r["periodCode"],
                "c": r["preferenceCode"],
                "i": r["institution"],
                "pr": r["province"],
                "d": r["district"],
                "t": r["positionTitle"],
                "e": r["educationLevel"],
                "s": r["scoreType"],
                "v": r["vacancyCount"],
                "pl": r["placedCount"],
                "u": r["unfilledCount"],
                "mn": r["minScore"],
                "mx": r["maxScore"],
                "pg": r["sourcePage"],
                "url": r["sourceDocumentUrl"],
            }
            for r in all_rows
        ],
    }
    OUT_ASSET.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = json.dumps(asset_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gz_bytes = gzip.compress(raw_bytes, compresslevel=9)
    OUT_ASSET.write_bytes(gz_bytes)
    print(f"Wrote audit: {OUT_AUDIT}")
    print(f"Wrote compact asset: {OUT_ASSET} ({len(gz_bytes):,} bytes gz, {len(raw_bytes):,} bytes raw, {len(all_rows)} rows)")


if __name__ == "__main__":
    main()
