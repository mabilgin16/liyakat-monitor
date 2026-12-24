# Stage 5.4.1 — Final Data Quality Hotfix File Change Inventory

## Modified Files
- `collector/collector/universal_classifier.py`: Added generic info page exclusion patterns, `classify_unresolved_bucket(...)` for transparent `REVIEW_REQUIRED` auditing, and dynamic date-first `compute_campaign_state(...)` so explicit `APPLICATION_OPEN` never overrides verified deadlines or missing dates.
- `collector/collector/dedup_and_validation.py`: Added `deduplicate_campaigns_globally(...)` for cross-namespace canonical campaign merging across all institutions (KPSS central periods, official ref IDs, canonical URLs, 24-hex hash suffixes, and institutional title/event matching) with missing ID repair and explicit position remapping/deduplication audits.
- `collector/reconcile_stage5_4_1.py`: Added `KPSS_2026_2_DATE_EVIDENCE` (verified from archived official PDF: `2026-12-17` to `2026-12-24T23:59:59+03:00`, separate `16:00` info update deadline), official evidence metadata for active opportunities, tombstone enforcement, `include_verified_campaigns` flag, global deduplication integration, `campaignIdAliases`, `reconciliationAudit`, `positionAudit`, and `reviewRequiredBucketBreakdown`.
- `collector/monitor_service.py`: Integrated `reconcile_snapshot_data(...)` and `sanitize_monitor_state(...)` into `run_collection_cycle(...)`, skipped redundant duplicate-endpoint alias fetches (e.g. `osym_amendments`, `osym_catalog`, `osym_historical_results`), enforced `excluded_invalid_ids` tombstones on ingest, and persisted `campaign_id_aliases`.
- `collector/manifest_verify.py`: Added `find_openssl_executable()` (PATH + Git for Windows / Win64 OpenSSL locations) and graceful `OpenSSLNotFoundError` handling with actionable Windows PowerShell instructions.
- `collector/verify_artifact_stage5_4_1.py`: Converted module docstring to raw string `r"""` (fixing `SyntaxWarning` on line 17), added 4 strengthened regression checks (`global_campaign_deduplication`, `kpss_2026_2_official_dates`, `active_opportunities_have_official_evidence`, `osym_1822_positions_preserved`), and enriched JSON report with canonical dedup, official date evidence, active evidence, position audit, and unresolved bucket breakdown.
- `collector/MIGRATION_AND_ROLLBACK_TR.md`: Documented Git for Windows OpenSSL `PATH` setup in PowerShell and signature verification behavior.
- `app/src/main/java/com/example/data/local/LiyakatDaos.kt`: Added alias migration lookup/update queries on `SavedAndTrackingDao`.
- `app/src/main/java/com/example/data/snapshot/SnapshotImporter.kt`: Parsed `campaignIdAliases` and migrated `saved_announcements` (preserving notes/position refs without duplicates) and `application_tracking` rows inside `database.withTransaction` while marking stale alias announcements as `SUPERSEDED`.

## Added Files
- `collector/tests/test_stage5_4_1_final.py`: Regression suite covering 5-ID KPSS-2026/2 dedup, generic cross-namespace dedup, missing ID repair, canonical URL normalization, deadline boundaries, generic info page exclusion, unverified active opportunity rejection, tombstone resurrection blocking, production pipeline reconciliation, missing required files, missing OpenSSL graceful error, historical 10,980 integrity, and zero `SyntaxWarning`.
- `app/src/test/java/com/example/LiyakatStage541FinalUnitTest.kt`: Robolectric test verifying Room alias merging preserves favorites, personal notes, and application tracking.
- `collector/FILE_CHANGES_STAGE5_4_1.md`: This change inventory.

## Regenerated Baseline Artifacts
- `collector/data/liyakat_snapshot_v4_reconciled.json.gz`
- `collector/data/reconciliation_report_stage5_4_1.json`

## Unchanged / Protected
- Existing ECDSA P-256 key pair and GitHub Secrets (`LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM`, `LIYAKAT_MANIFEST_PUBLIC_KEY_PEM`).
- `collector/data/liyakat_historical_v5.json.gzbin` (10,980 records, SHA-256 `405f138da326c593435c0d73875c252617860f1f7261d4b5bf825de48795b803`).
- `collector/data/liyakat_snapshot_v3.json.gz` (original baseline with 1,822 ÖSYM positions).
- GitHub workflow publishing/scheduling state (unchanged; no deployment, release publication, or scheduling enabled).
