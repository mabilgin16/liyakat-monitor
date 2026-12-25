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

## Aşama 5.4.3 Final Hedefli Düzeltme (`stage5.4.3-final`)
- `collector/collector/universal_classifier.py`: `REVIEW_EVENT_IDENTITY_CONFLICT` triyaj durumu eklendi; DHY idari/tebligat/kura eşleşmeleri dönem numarasından bağımsız olarak (`devlet hizmeti? yükümlülüğü`, `dhy`, `tebligat`, `kur'a`, `bildirim`) genelleştirildi; Sahil Güvenlik 4 statik referans sayfası (`sözleşmeli personel`, `uzman erbaş`, `astsubay`, `subay` ve ilgili URL slug'ları) `GENERAL_INSTITUTIONAL_INFO` / `QUARANTINE_GENERAL_INFO` olarak ayrıldı.
- `collector/collector/dedup_and_validation.py`: `extract_event_identity(...)` ve `detect_event_identity_conflicts(...)` eklendi; sınav/mülakat/kura duyurularının yalnızca başlık eşitliğine göre birleştirilmesi kaldırıldı; kanıtsız aynı başlıklı farklı non-root URL'ler (ör. `duyuru-1/` vs `duyuru-3/`) birleştirilmeden `IDENTITY_CONFLICT_REVIEW_REQUIRED` ile inceleme kuyruğuna alındı. Hyphen-ayrılmış `duyuru-N/` / `ilan-N/` URL sonekleri yakalanır.
- `collector/collector/classification.py`: Gerçek `subay alımı` / `astsubay alımı` duyurularının eski başlık filtresinde düşmesini engellemek için `_NEW_RECRUITMENT_RE` güncellendi.
- `collector/collector/live_adapters.py`: `_classify_universal(...)` çağrısına `url=abs_url` eklendi; keşif aşamasında `isExcludedNonRecruitment` kayıtları filtrelenip `filtered_out` altında sayıldı; pozisyon üretimi `not u_cls["isExcludedNonRecruitment"] and u_cls["announcementEvent"] == "ORIGINAL_RECRUITMENT"` ile sınırlandı.
- `collector/reconcile_stage5_4_1.py`: `detect_event_identity_conflicts(...)` eklendi; `reviewQueue["identityConflicts"]`, `identityConflictCount` ve `eventIdentityStats` rapora/denetime eklendi.
- `collector/monitor_service.py`: `eventIdentityStatus`, `identityConflictPartnerIds`, `identityConflictReason`, `officialReferenceNumber`, `officialDocumentId`, `examDateIso` alanları korundu; `reconciliation_summary` içine `identityConflictCount` ve `eventIdentityStats` eklendi.
- `collector/verify_artifact_stage5_4_3.py`: `no_duplicate_examination_announcements` kontrolü olay kimliği duyarlı hale getirildi (doğrulanmış çiftler ve bayraksız belirsiz çakışmalar FAIL; ayrı doğrulanmış olaylar PASS; açıkça kuyruklanmış belirsiz çakışmalar `QUEUED_FOR_REVIEW_NOT_MERGED` ve `unresolvedEventIdentityConflictsCount` olarak dürüstçe raporlanır); `reviewQueue["identityConflicts"]` zorunlu kılındı; 8. kontrol (`no_dhy_or_coast_guard_static_pages_as_potential_recruitment`) eklendi.
- `collector/tests/test_stage5_4_3_final.py`: 7 zorunlu regresyon testi + canlı adaptör keşif testi + sentetik Run #5 V8 uçtan uca doğrulayıcı testi eklendi (toplam 112/112 Python testi geçti).

## Aşama 5.4.3 Final Referans Bütünlüğü Düzeltmesi (`stage5.4.3-integrity`)
- `collector/collector/dedup_and_validation.py`:
  - `enforce_referential_integrity(...)` eklendi (sabit nokta döngüsü, max 16 geçiş):
    - Alias zinciri çözümleme ve alias döngüsü kırma (`ALIAS_CYCLE_BROKEN`), ardından öz-referans ve ebeveyn döngüsü kırma (`CYCLE_BROKEN`).
    - Geçerli korunan `ORIGINAL_RECRUITMENT` ebeveynlere `parentAnnouncementId`, `linkedRecruitmentId` ve `campaignId` senkronizasyonu (`aliasedFromParentId` izi).
    - Karantinaya alınan alım dışı ebeveynlerin (ör. `saglik_9b50b5ae29cab5132d822796` 132. DHY -> `saglik_df217ed6a1bb0fa8e6202caf`) bağımlı takip duyurularında: bağımsız dış alım kanıtı yoksa `DEPENDENT_ON_QUARANTINED_PARENT` ile karantina; varsa veya ebeveyn eksikse `REVIEW_UNLINKED_FOLLOW_UP` olarak koruma, aktif `parentAnnouncementId`/`linkedRecruitmentId` temizleme ve `originalParentAnnouncementId` denetim izi.
    - `_is_confirmed_non_recruitment_removal(...)` içindeki `EXCLUDED_` öneki normalize edilerek üst katman `monitor_service.py` karantina kayıtlarıyla tam uyum sağlandı.
    - `REVIEW_EVENT_IDENTITY_CONFLICT` kayıtları asla birleştirilmeden veya karantinaya alınmadan korunur; sarkık `campaignIdAliases`, `identityConflictPartnerIds` ve yetim pozisyonlar temizlenir.
  - `link_follow_up_events(...)`: açıkça kırık/karantinadan ayrılmış `parentReferenceStatus` değerine sahip kayıtları ilgisiz başka kampanyaya yanlış bağlamaz.
- `collector/collector/universal_classifier.py` & `collector/collector/classification.py`: `_LOTTERY_ANN_RE` içine `kura liste` eklendi.
- `collector/reconcile_stage5_4_1.py`:
  - `reconcile_snapshot_data(...)`: `prior_removed_records` desteği eklendi; `deduplicate_campaigns_globally` sonrasında ve `link_follow_up_events` öncesinde ön bütünlük geçişi, `link_follow_up_events` + `detect_event_identity_conflicts` sonrasında ise nihai bütünlük geçişi çalıştırılır.
  - `reviewQueue["unlinkedFollowUp"]`, `reconciliationAudit["referentialIntegrityAudit"]`, `orphanReferencesBefore` ve `orphanReferencesAfter` eklendi.
- `collector/monitor_service.py`:
  - `_normalize_announcement_for_snapshot`: snake_case `parent_announcement_id` alanı korundu.
  - Yeni dışlanan kayıtlar `merged_anns`'den düşürülür; `prior_removed_records=quarantined_records` `reconcile_snapshot_data(...)` çağrısına aktarılır.
  - `apply_reconciliation=False` yolunda da `enforce_referential_integrity(...)` zorunlu çalıştırılır; karantina dalında ve başarı dalında sarkık `campaign_id_aliases` ve `canonical_dedup_index` girdileri temizlenir.
- `collector/tests/test_stage5_4_3_integrity.py`: 10 kapsamlı regresyon testi eklendi (Run #5 132. DHY bağımlısı, bağımsız kanıtlı takip, eksik ebeveyn, çok adımlı alias, kademeli çoklu bağımlı, `duyuru-1`/`duyuru-3` kimlik çakışması korunumu, döngüsel ebeveyn/alias, idempotence, `monitor_service.py` her iki mod ve sentetik Run #5 V8 üzerinde 24/24 doğrulayıcı geçişi). Toplam 122/122 test geçti.
- `collector/verify_artifact_stage5_4_3.py`: Değiştirilmedi; tüm 24 bağımsız kontrol eksiksiz korundu.

## Dokunulmayan Alanlar
- Android uygulama kodu, UI, Gradle, Firebase, reklam, faturalandırma.
- ECDSA P-256 anahtar çifti ve GitHub Secrets (`LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM`, `LIYAKAT_MANIFEST_PUBLIC_KEY_PEM`).
- GitHub Actions otomatik zamanlama ve sürüm yayımlama (kapalı kalmaya devam eder).
- `collector/data/liyakat_historical_v5.json.gzbin` (10.980 kayıt, SHA-256 değişmedi).
- `collector/verify_artifact_stage5_4_1.py` ve `collector/verify_artifact_stage5_4_3.py`.
