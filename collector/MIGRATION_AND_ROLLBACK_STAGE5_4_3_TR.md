# Liyakat — Aşama 5.4.3 Geçiş, Doğrulama ve Geri Alma Kılavuzu (TR)

## Önemli Durum Notu
- Gerçek GitHub Actions Run #3 V6 artifact dosyası bu çalışma alanında bulunmadığından **AI Studio içinde test edilmemiştir** (`actualRun3V6ArtifactTested: false`).
- Tüm doğrulama ve regresyon testleri yerel taban snapshot (`liyakat_snapshot_v3.json.gz`), arşivlenmiş ÖSYM KPSS-2026/2 resmi PDF'i, sentetik V5/V6 regresyon test paketleri ve 10.980 tarihsel kayıt üzerinde çalıştırılmıştır.
- Yayınlama ve otomatik zamanlama **kapalı** tutulmuştur. Güvenlik anahtarları ve GitHub Secrets değiştirilmemiştir.

## Windows PowerShell ile Gerçek Run #3 V6 Artifact Doğrulaması
`liyakat-monitor-stage5.4.3.zip` arşivini açtıktan sonra gerçek GitHub Run #3 artifact dosyanız üzerinde çalıştırın (orijinal artifact **asla değiştirilmez**):

```powershell
# (İsteğe bağlı) ECDSA P-256 doğrulaması için Git for Windows OpenSSL PATH'te olmalıdır:
# $env:Path += ";C:\Program Files\Git\usr\bin"

py collector\verify_artifact_stage5_4_3.py `
  --artifact .\liyakat-snapshot-dist.zip `
  --report .\stage5_4_3_artifact_verification_report.json `
  --reconciled-output .\liyakat_snapshot_reconciled_v7.json.gz
```

İmzayı zorunlu kılmak için `--public-key-file .\owner_public.pem --require-signature` parametrelerini ekleyin.

## Platform Notu (`fcntl` Dosya Kilidi)
- `collector/monitor_service.py` içindeki `ExecutionLock` Linux/POSIX üretim ortamı (GitHub Actions Ubuntu runner) için `fcntl.flock` kullanır ve bu davranış **korunmuştur**.
- Windows ortamında Python `fcntl` modülü yerel olarak bulunmadığından `monitor_service.py` kilitleme kodu doğrudan Windows'ta çalıştırılamaz; ancak bağımsız doğrulayıcı (`verify_artifact_stage5_4_3.py`) ve `reconcile_stage5_4_1.py` yalnızca standart kütüphane kullanır ve Windows'ta sorunsuz çalışır.

## Geçiş (Migration) Adımları
1. Mevcut `collector/data/monitor_state.json` ve son iyi snapshot dosyasını yedekleyin.
2. `collector/data/liyakat_historical_v5.json.gzbin` dosyasının SHA-256 özetini doğrulayın (`405f138da326c593435c0d73875c252617860f1f7261d4b5bf825de48795b803`).
3. Yeni `liyakat-monitor-stage5.4.3.zip` dosyalarını onayınızdan sonra depoya aktarın (otomatik dağıtım yapılmamıştır).
4. Önce `validate_only` modunda manuel GitHub Actions koşusu yapıp oluşan `stage5_4_3_artifact_verification_report.json` raporunu inceleyin.

## Geri Alma (Rollback)
1. Önceki commit (`7b56c70`) durumuna `git revert` veya yedeklenen `liyakat-monitor-stage5.4.1-patched.zip` ile dönün.
2. Yedeklenen `monitor_state.json` dosyasını geri yükleyin (`excluded_invalid_ids` ve `campaign_id_aliases` alanları önceki sürümle geriye uyumludur).
3. Tarihsel arşiv (`10.980` kayıt) değiştirilmediğinden ek geri alma gerekmez.
