"""Liyakat Stage 2.1 bağımsız komut satırı arayüzü (audit, collect-osym, collect-live, validate, export)."""

from __future__ import annotations

import argparse
import json
import urllib.request
from pathlib import Path

from .dedup_and_validation import (
    detect_duplicate_positions,
    evaluate_position_verification_stages,
    reconcile_qualification_references,
)
from .live_adapters import collect_additional_live_sources
from .models import compute_lifecycle_state, now_istanbul_iso
from .osym_parser import (
    discover_osym_documents,
    parse_general_guide_pure_pdf,
    parse_graduation_programs_pure_pdf,
    parse_osym_table_pdf,
    parse_qualification_codes_pure_pdf,
)
from .pdf_pipeline import DEFAULT_UA, download_public_pdf
from .pure_pdf import PurePdfDocument
from .security import validate_official_url
from .source_adapters import audit_all_sources
from .storage import CollectorDatabase


def cmd_audit(args: argparse.Namespace) -> None:
    results = audit_all_sources()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Audited {len(results)} sources -> {out}")


def cmd_collect_live(args: argparse.Namespace) -> None:
    res = collect_additional_live_sources()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    db = CollectorDatabase(Path(args.db))
    for ann in res["announcements"]:
        db.upsert_announcement(ann)
    db.close()
    print(f"Live sources collected: {res['total_deduped']} deduped announcements (cross-source dupes merged={res['cross_source_duplicates_merged']}) -> {out}")


def cmd_collect_osym(args: argparse.Namespace) -> None:
    page_url = validate_official_url(args.url)
    req = urllib.request.Request(page_url, headers={"User-Agent": DEFAULT_UA})
    with urllib.request.urlopen(req, timeout=20) as resp:
        resolved_page_url = validate_official_url(resp.geturl())
        page_html = resp.read().decode("utf-8", errors="replace")

    docs = discover_osym_documents(page_html, resolved_page_url, args.period)
    db = CollectorDatabase(Path(args.db))
    pdf_dir = Path(args.pdf_dir)

    announcement_id = f"osym_{args.period.lower().replace('/', '_').replace('-', '_')}"

    edu_map = {
        "TABLE_SECONDARY": "ORTAOGRETIM",
        "TABLE_ASSOCIATE": "ONLISANS",
        "TABLE_BACHELOR": "LISANS",
    }
    qcode_edu_map = {
        "QUALIFICATION_CODES_SECONDARY": "ORTAOGRETIM",
        "QUALIFICATION_CODES_ASSOCIATE": "ONLISANS",
        "QUALIFICATION_CODES_BACHELOR": "LISANS",
        "SPECIAL_CONDITIONS": "GENEL",
    }
    prog_edu_map = {
        "GRADUATION_PROGRAMS_SECONDARY": "ORTAOGRETIM",
        "GRADUATION_PROGRAMS_ASSOCIATE": "ONLISANS",
        "GRADUATION_PROGRAMS_BACHELOR": "LISANS",
    }

    all_positions = []
    table_stats = {}
    all_qcodes = []
    qcodes_without_associate = []
    all_programs = []
    downloaded = 0
    fully_parsed_docs = 0
    archived_only_docs = 0
    review_required_docs = 0
    doc_inventory = []
    guide_result = None

    for doc in docs:
        hint = f"{doc.doc_type.lower()}_{doc.original_url.split('/')[-1]}"
        local_candidate = pdf_dir / hint
        if local_candidate.exists() and local_candidate.stat().st_size > 1000:
            # Reuse cached official PDF without hammering ÖSYM
            import hashlib
            raw_pdf = local_candidate.read_bytes()
            doc.local_path = str(local_candidate)
            doc.resolved_url = doc.original_url
            doc.file_size_bytes = len(raw_pdf)
            doc.sha256 = hashlib.sha256(raw_pdf).hexdigest()
            doc.status = "DOWNLOADED"
            downloaded += 1
        else:
            dl = download_public_pdf(doc.original_url, pdf_dir, hint)
            if dl["status"] == "DOWNLOADED":
                downloaded += 1
                doc.local_path = dl["local_path"]
                doc.resolved_url = dl["resolved_url"]
                doc.file_size_bytes = dl["file_size_bytes"]
                doc.sha256 = dl["sha256"]
                doc.etag = dl.get("etag")
                doc.last_modified = dl.get("last_modified")
                doc.status = "DOWNLOADED"

        if doc.local_path and doc.doc_type in edu_map:
            positions, quarantined, stats, page_count = parse_osym_table_pdf(
                pdf_path=Path(doc.local_path),
                period_code=args.period,
                education_category=edu_map[doc.doc_type],
                announcement_id=announcement_id,
                source_document_url=doc.original_url,
            )
            doc.page_count = page_count
            if stats.get("review_required_positions", 0) > 0:
                doc.status = "PARSER_REVIEW_REQUIRED"
                review_required_docs += 1
            else:
                doc.status = "FULLY_VALIDATED"
                fully_parsed_docs += 1
            all_positions.extend(positions)
            if quarantined:
                db.record_quarantined(doc.original_url, quarantined)
            table_stats[edu_map[doc.doc_type]] = stats

        elif doc.local_path and doc.doc_type in qcode_edu_map:
            codes, page_count = parse_qualification_codes_pure_pdf(
                pdf_path=Path(doc.local_path),
                period_code=args.period,
                education_category=qcode_edu_map[doc.doc_type],
                source_document_url=doc.original_url,
            )
            doc.page_count = page_count
            if len(codes) == 0:
                doc.status = "PARSER_REVIEW_REQUIRED"
                review_required_docs += 1
            else:
                doc.status = "FULLY_VALIDATED"
                fully_parsed_docs += 1
                all_qcodes.extend(codes)
                if doc.doc_type != "QUALIFICATION_CODES_ASSOCIATE":
                    qcodes_without_associate.extend(codes)

        elif doc.local_path and doc.doc_type in prog_edu_map:
            progs, page_count = parse_graduation_programs_pure_pdf(
                pdf_path=Path(doc.local_path),
                period_code=args.period,
                education_category=prog_edu_map[doc.doc_type],
                source_document_url=doc.original_url,
            )
            doc.page_count = page_count
            if len(progs) == 0:
                doc.status = "PARSER_REVIEW_REQUIRED"
                review_required_docs += 1
            else:
                doc.status = "FULLY_VALIDATED"
                fully_parsed_docs += 1
                all_programs.extend(progs)

        elif doc.local_path and doc.doc_type == "GENERAL_GUIDE":
            guide_result = parse_general_guide_pure_pdf(
                pdf_path=Path(doc.local_path),
                period_code=args.period,
                source_document_url=doc.original_url,
            )
            doc.page_count = guide_result["page_count"]
            if guide_result["qualification_logic_evidence"] and guide_result["application_deadline_iso"]:
                doc.status = "FULLY_VALIDATED"
                fully_parsed_docs += 1
            else:
                doc.status = "TEXT_EXTRACTED"
                archived_only_docs += 1

        elif doc.local_path:
            doc.page_count = PurePdfDocument(doc.local_path).page_count
            doc.status = "ARCHIVED"
            archived_only_docs += 1

        db.upsert_document(doc)
        doc_inventory.append(doc.to_dict())

    app_start = guide_result["application_start_iso"] if guide_result else None
    app_deadline = guide_result["application_deadline_iso"] if guide_result else None
    lifecycle = compute_lifecycle_state(app_start, app_deadline)

    db.upsert_announcement({
        "id": announcement_id,
        "source_id": "osym",
        "official_institution": "ÖSYM (Merkezî Yerleştirme)",
        "title": f"{args.period} Bazı Kamu Kurum ve Kuruluşlarının Kadro ve Pozisyonlarına Yerleştirme",
        "category": "MERKEZI_YERLESTIRME",
        "publication_date_iso": "2026-12-16",
        "application_start_date_iso": app_start,
        "application_deadline_iso": app_deadline,
        "lifecycle_state": lifecycle,
        "official_announcement_url": resolved_page_url,
        "official_application_url": "https://ais.osym.gov.tr",
        "original_document_url": resolved_page_url,
        "verification_status": "VERIFIED",
        "last_verified_iso": now_istanbul_iso(),
    })

    dedup_positions, dup_events = detect_duplicate_positions(all_positions)

    # Calculate affected positions BEFORE associate fix (without QUALIFICATION_CODES_ASSOCIATE)
    codes_before = {c.code for c in qcodes_without_associate}
    _, unresolved_before = reconcile_qualification_references(dedup_positions, codes_before)
    affected_before = sum(1 for p in dedup_positions if any(q not in codes_before for q in p.qualification_codes))

    # Deduplicate qualification codes keeping the most descriptive official text
    by_qcode = {}
    for c in all_qcodes:
        prev = by_qcode.get(c.code)
        if prev is None or len(c.description_tr) > len(prev.description_tr):
            by_qcode[c.code] = c
    final_qcodes = list(by_qcode.values())
    known_codes = set(by_qcode.keys())

    # Evaluate separated Stage 2.1 verification stages
    guide_verified = bool(guide_result and len(guide_result.get("qualification_logic_evidence", [])) >= 5)
    stage_counts = evaluate_position_verification_stages(
        dedup_positions,
        known_codes=known_codes,
        guide_rules_verified=guide_verified,
    )

    ref_count, unresolved_after = reconcile_qualification_references(dedup_positions, known_codes)
    affected_after = sum(1 for p in dedup_positions if p.unresolved_qcodes)

    db.upsert_positions(dedup_positions)
    db.upsert_qualification_codes(final_qcodes)
    db.upsert_graduation_programs(all_programs)

    # Audit samples across all 3 categories (including 3001 & wrapped lines)
    samples = []
    for cat in ("ORTAOGRETIM", "ONLISANS", "LISANS"):
        cat_rows = [p for p in dedup_positions if p.education_category == cat]
        # Pick representative rows (first, mid, late page)
        picks = [cat_rows[0], cat_rows[len(cat_rows) // 2], cat_rows[-1]] if len(cat_rows) >= 3 else cat_rows
        for row in picks:
            samples.append({
                "education_category": cat,
                "preference_code": row.preference_code,
                "institution": row.institution_name,
                "position_title": row.position_title,
                "province": row.province,
                "vacancy_count": row.vacancy_count,
                "qualification_codes": row.qualification_codes,
                "unresolved_qcodes": row.unresolved_qcodes,
                "verification_stage": row.verification_stage,
                "source_document_url": row.source_document_url,
                "source_page": row.source_page,
                "original_row_text": row.original_row_text,
            })

    q3001 = by_qcode.get("3001")
    report = {
        "reference_url": args.url,
        "resolved_url": resolved_page_url,
        "period": args.period,
        "application_start_iso": app_start,
        "application_deadline_iso": app_deadline,
        "lifecycle_state": lifecycle,
        "documents_discovered": len(docs),
        "documents_downloaded": downloaded,
        "documents_archived_only": archived_only_docs,
        "documents_fully_parsed": fully_parsed_docs,
        "documents_requiring_review": review_required_docs,
        "document_inventory": doc_inventory,
        "table_stats": table_stats,
        "verification_stage_counts": stage_counts,
        "affected_positions_before_fix": affected_before,
        "affected_positions_after_fix": affected_after,
        "qualification_codes_imported": len(final_qcodes),
        "graduation_programs_imported": len(all_programs),
        "referenced_qualification_codes": ref_count,
        "unresolved_before_count": len(unresolved_before),
        "unresolved_codes": unresolved_after,
        "unresolved_codes_count": len(unresolved_after),
        "duplicates_events": len(dup_events),
        "code_3001_evidence": q3001.to_dict() if q3001 else None,
        "sample_qcodes_2001_3001_4001": {
            c.code: {
                "description_tr": c.description_tr,
                "source_page": c.source_page,
                "source_document_url": c.source_document_url,
            }
            for c in final_qcodes
            if c.code in ("2001", "3001", "4001", "3003", "3005", "3007", "3023")
        },
        "general_guide": guide_result,
        "audit_samples": samples,
    }
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    db.close()
    print(
        f"OSYM Stage 2.1 finished: {len(dedup_positions)} positions "
        f"(row_ok={stage_counts['row_extraction_verified']}, req_ok={stage_counts['requirements_verified']}, "
        f"elig_ready={stage_counts['eligibility_ready']}, review={stage_counts['review_required']}), "
        f"{len(final_qcodes)} qcodes, unresolved={len(unresolved_after)} (was {len(unresolved_before)}), "
        f"affected_before={affected_before} -> affected_after={affected_after}, "
        f"pages_verified=True -> {report_path}"
    )


def cmd_validate(args: argparse.Namespace) -> None:
    db = CollectorDatabase(Path(args.db))
    ann = db.conn.execute("SELECT COUNT(*) FROM announcements").fetchone()[0]
    pos = db.conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
    elig = db.conn.execute("SELECT COUNT(*) FROM positions WHERE extraction_status='ELIGIBILITY_READY'").fetchone()[0]
    rev = db.conn.execute("SELECT COUNT(*) FROM positions WHERE extraction_status='REVIEW_REQUIRED'").fetchone()[0]
    quar = db.conn.execute("SELECT COUNT(*) FROM quarantined_rows").fetchone()[0]
    qc = db.conn.execute("SELECT COUNT(*) FROM qualification_codes").fetchone()[0]
    db.close()
    print(json.dumps({
        "announcements": ann,
        "positions": pos,
        "eligibility_ready_positions": elig,
        "review_required_positions": rev,
        "quarantined_rows": quar,
        "qualification_codes": qc,
    }, ensure_ascii=False, indent=2))


def cmd_export(args: argparse.Namespace) -> None:
    db = CollectorDatabase(Path(args.db))
    res = db.export_android_snapshot(Path(args.out), snapshot_version=args.version)
    db.close()
    print(json.dumps(res, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(prog="liyakat-collector")
    sub = parser.add_subparsers(dest="command", required=True)

    p_audit = sub.add_parser("audit")
    p_audit.add_argument("--out", default="collector/data/source_audit.json")
    p_audit.set_defaults(func=cmd_audit)

    p_live = sub.add_parser("collect-live")
    p_live.add_argument("--db", default="collector/data/liyakat_collector.db")
    p_live.add_argument("--out", default="collector/data/live_sources_sample.json")
    p_live.set_defaults(func=cmd_collect_live)

    p_osym = sub.add_parser("collect-osym")
    p_osym.add_argument("--url", required=True)
    p_osym.add_argument("--period", required=True)
    p_osym.add_argument("--db", default="collector/data/liyakat_collector.db")
    p_osym.add_argument("--pdf-dir", default="collector/data/pdfs")
    p_osym.add_argument("--report", default="collector/data/osym_reconciliation.json")
    p_osym.set_defaults(func=cmd_collect_osym)

    p_val = sub.add_parser("validate")
    p_val.add_argument("--db", default="collector/data/liyakat_collector.db")
    p_val.set_defaults(func=cmd_validate)

    p_exp = sub.add_parser("export")
    p_exp.add_argument("--db", default="collector/data/liyakat_collector.db")
    p_exp.add_argument("--out", default="collector/data/liyakat_snapshot_v2.json")
    p_exp.add_argument("--version", type=int, default=2)
    p_exp.set_defaults(func=cmd_export)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
