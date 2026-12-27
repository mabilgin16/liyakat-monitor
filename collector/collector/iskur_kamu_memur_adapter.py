#!/usr/bin/env python3
"""
Stage 5.7.1 — Separate İŞKUR Kamu Memur Alım İlanları adapter.
Keeps civil-servant / contracted announcements strictly separate from Kurumdışı worker listings.
"""

from __future__ import annotations

import json
from typing import Any

from .iskur_nationwide_adapter import collect_iskur_portal, IskurHttpClient

KAMU_MEMUR_ROOT_URL = "https://iskur.gov.tr/ilanlar/kamu-memur-alim-ilanlari/"


def collect_iskur_kamu_memur(
    fetch_all_empty_provinces: bool = False,
    fetch_pdfs: bool = True,
    max_pdfs: int = 100,
    max_workers: int = 3,
    min_interval_seconds: float = 0.12,
    previous_state: dict[str, Any] | None = None,
    client: IskurHttpClient | None = None,
    require_complete_map: bool = False,
) -> dict[str, Any]:
    return collect_iskur_portal(
        root_url=KAMU_MEMUR_ROOT_URL,
        source_kind="kamu_memur",
        fetch_all_empty_provinces=fetch_all_empty_provinces,
        fetch_pdfs=fetch_pdfs,
        max_pdfs=max_pdfs,
        max_workers=max_workers,
        min_interval_seconds=min_interval_seconds,
        previous_state=previous_state,
        client=client, require_complete_map=require_complete_map,
    )


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="İŞKUR Kamu Memur Alım İlanları adapter (Stage 5.7.1)")
    ap.add_argument("--no-pdfs", action="store_true")
    ap.add_argument("--max-pdfs", type=int, default=100)
    ap.add_argument("--output", type=str, default="")
    args = ap.parse_args()

    res = collect_iskur_kamu_memur(fetch_pdfs=not args.no_pdfs, max_pdfs=args.max_pdfs)
    payload = json.dumps(res, ensure_ascii=False, indent=2)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(payload)
    else:
        print(payload[:4000])
    raise SystemExit(0 if res.get("ok") else 1)
