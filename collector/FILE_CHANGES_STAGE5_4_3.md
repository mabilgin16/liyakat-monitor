# Liyakat — Aşama 5.4.3 Dosya Değişiklik Envanteri

## Değiştirilen Dosyalar
1. `collector/collector/universal_classifier.py`
   - `CLASSIFICATION_RULES_VERSION = "5.4.3-v1"` eklendi.
   - 19 evrensel kategori (`UNIVERSAL_CATEGORIES`) ve 8 triyaj kovası (`TRIAGE_DISPOSITIONS`: 4 inceleme/karantina kovası + 4 doğrulanmış yaşam döngüsü durumu) tanımlandı.
   - Genelleştirilmiş (sabit duyuru ID'siz) deterministik kurallar eklendi:
     - Kurum içi yer değiştirme / tayin / DHY / mazeret / yeniden atama kuraları (`INTERNAL_PERSONNEL_TRANSFER`)
     - Mevcut personelin kadroya geçişi / kurum içi atama (`INTERNAL_APPOINTMENT`)
     - Mevcut personele yönelik idari tebligat ve duyurular (`EXISTING_EMPLOYEE_NOTICE`)
     - Sosyal güvenlik, prim, vergi, yapılandırma ve genel mevzuat değişiklikleri (`UNRELATED_LEGISLATION`) — asla `DEADLINE_EXTENSION` sayılmaz
     - Sahil Güvenlik ve portal genel bilgilendirme/şartlar sayfaları (`GENERAL_INSTITUTIONAL_INFO` / `QUARANTINE_GENERAL_INFO`)
   - `evaluate_recruitment_evidence(...)`, `classify_triage_disposition(...)` ve 7 aşamalı `evaluate_active_opportunity_gate(...)` eklendi.
   - Geriye uyumlu `classify_record(...)` ve `classify_unresolved_bucket(...)` korundu.

2. `collector/collector/dedup_and_validation.py`
   - `_canonical_group_key_for_announcement`: Yinelenen sınav/mülakat/kura duyurularında küçük noktalama ve `iskur` vs `iskur_kurum_disi` kaynak alt-alanı farkları tekilleştirildi; kaynak referansları korundu.
   - `deduplicate_campaigns_globally`: `universalCategory`, `triageDisposition`, `classificationEvidence`, `quarantineReason`, `classificationRulesVersion`, `applicationInstructions` birleştirmede korundu.
   - `link_follow_up_events(...)`: Takip duyurularını yalnızca deterministik kanıt varsa ana kampanyaya bağlar; kanıt yoksa `unlinkedFollowUp = True` (`REVIEW_UNLINKED_FOLLOW_UP`) olarak işaretler.

3. `collector/reconcile_stage5_4_1.py`
   - Doğrulanmış aktif kampanyalara (`saglik_2026_8939_surekli_isci`, `adalet_2026_18_muhendis`, `adalet_2026_22_bilisim`, `osym_kpss_2026_2`) `applicationInstructions` ve `officialEvidence.applicationInstructions` eklendi.
   - Tüm kayıtlar tam kanıt alanlarıyla yeniden sınıflandırılır; `link_follow_up_events(...)` çalıştırılır; birleştirme/zenginleştirme sonrası `universalCategory` ve `classificationEvidence` idempotent şekilde yeniden hesaplanır.
   - Rapora `reviewQueue` (`potentialGenuineRecruitment`, `unlinkedFollowUp`), `quarantineBuckets` (`generalInfoPages`, `confirmedIrrelevant`), `universalCategoryBreakdown`, `triageDispositionBreakdown`, `followUpLinkStats` ve `activeOpportunityGateFailures` eklendi.

4. `collector/monitor_service.py`
   - `_normalize_announcement_for_snapshot`: Tam kanıt alanları `_classify_universal` içine aktarılır; yeni sınıflandırma meta verileri korunur.
   - Genişletilmiş `EXCLUDED_NON_RECRUITMENT_EVENTS` kayıtları gerekçeleriyle karantinaya alınır ve `excluded_invalid_ids` tombstone listesine kaydedilir (toplu doğrulama karantinasında bile bayat dirilmeyi önlemek için tombstone korunur).

## Yeni Dosyalar
5. `collector/source_coverage_audit_stage5_4_3.py` — 31 kaynaklı dürüst kapsam ve entegrasyon denetimi üreticisi.
6. `collector/data/source_coverage_audit_stage5_4_3.json` — Üretilmiş 31 kaynak kapsam raporu.
7. `collector/verify_artifact_stage5_4_3.py` — Harici Run #3 V6 artifact ZIP için bağımsız regresyon + 7 yeni Aşama 5.4.3 kontrollü doğrulayıcı.
8. `collector/tests/test_stage5_4_3.py` — 14 zorunlu kapsam + kalite kapısı + triyaj + bağlayıcı + kapsam denetimi + doğrulayıcı E2E + Linux `fcntl` kilidi test paketi.
9. `collector/CLASSIFICATION_AND_QUARANTINE_AUDIT_STAGE5_4_3.json` — Güncel taban sınıflandırma ve karantina özeti.
10. `collector/FILE_CHANGES_STAGE5_4_3.md` — Bu envanter dosyası.
11. `collector/MIGRATION_AND_ROLLBACK_STAGE5_4_3_TR.md` — Türkçe geçiş, çalıştırma ve geri alma kılavuzu.

## Dokunulmayan Alanlar
- Android uygulama kodu, UI, Gradle, Firebase, reklam, faturalandırma.
- ECDSA P-256 anahtar çifti ve GitHub Secrets (`LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM`, `LIYAKAT_MANIFEST_PUBLIC_KEY_PEM`).
- GitHub Actions otomatik zamanlama ve sürüm yayımlama (kapalı kalmaya devam eder).
- `collector/data/liyakat_historical_v5.json.gzbin` (10.980 kayıt, SHA-256 değişmedi).
- `collector/verify_artifact_stage5_4_1.py` (geriye uyumluluk için korundu).
