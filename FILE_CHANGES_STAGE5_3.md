# Aşama 5.3 Dosya Değişiklik Envanteri (`mabilgin16/liyakat-monitor`)

## Eklenen Dosyalar
- `collector/collector/turkish_numbers.py` — Bağlama duyarlı Türkçe/İngilizce sayı ayrıştırıcı (`8.939` -> `8939`)
- `collector/collector/classification.py` — 20 tür deterministik duyuru sınıflandırma ve kaynak bağlama motoru
- `collector/tests/test_stage5_3.py` — Aşama 5.3 regresyon test paketi
- `collector/data/source_audit_stage5_3.json` — 31 resmî kaynağın canlı denetim raporu
- `MIGRATION_AND_ROLLBACK_TR.md` — Türkçe geçiş ve geri alma kılavuzu
- `FILE_CHANGES_STAGE5_3.md` — Bu dosya

## Değiştirilen Dosyalar
- `.github/workflows/liyakat-monitor.yml` — Node.js 24 uyumlu 40 karakter SHA-pinned Actions sürümleri; `schedule:` hâlâ kapalı
- `collector/collector/dedup_and_validation.py` — Kanonik kaynak takma adları, URL normalleştirme ve idempotent tekilleştirme
- `collector/collector/live_adapters.py` — Yeni sayı ayrıştırıcı, 20 tür sınıflandırıcı, İŞKUR alt kategori ayrımı, `LIVE_IMPORT_VERIFIED` sıkılaştırması ve tarih kökeni alanları
- `collector/monitor_service.py` — Kalıcı `canonical_dedup_index`, ilgisiz haber baskılama, güvenli yeniden eşleme
- `collector/manifest_verify.py` — Geçmiş arşiv (`historicalSha256` / `historicalSizeBytes`) doğrulaması
- `collector/monitoring_schedule.json` — `schedule_version: "stage5.3-v1"` ve `osym_amendments` kanonik eşlemesi
- `collector/data/monitor_state.json` — Temiz başlangıç `canonical_dedup_index` alanı
- `DEPLOYMENT_TR.md` — Bağımsız yerel açık anahtar doğrulama komutları
- `README.md` — Aşama 5.3 özeti

## Kaldırılan Dosyalar
- Yok (geriye dönük uyumluluk korundu; `liyakat_historical_v4.json.gzbin`, PDF, Android kodu ve önbellekler dışarıda bırakıldı).
