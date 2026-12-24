# Aşama 5.4.1 — Veri Mutabakatı, Geçiş ve Geri Alma (Rollback) Rehberi

## 1. Veri Mutabakatını Çalıştırma (İdempotent)
Mevcut veya GitHub Actions Run #2'den indirilen herhangi bir snapshot dosyasını yeniden sınıflandırmak, geçersiz/taziye/kurum içi duyuruları ayıklamak ve önbellekteki bayat kayıtları temizlemek için:

```bash
PYTHONPATH=collector python3 collector/reconcile_stage5_4_1.py \
  --input collector/data/liyakat_snapshot_v3.json.gz \
  --output collector/data/liyakat_snapshot_v4_reconciled.json.gz \
  --report collector/data/reconciliation_report_stage5_4_1.json \
  --state collector/data/monitor_state.json
```

> **Not:** GitHub workflow run #2'nin ürettiği `liyakat_snapshot_v5.json.gz` bu paketin hazırlandığı çalışma alanında bulunmamaktadır. İndirdiğinizde `--input /yol/liyakat_snapshot_v5.json.gz` parametresiyle aynı aracı doğrudan çalıştırarak mutabakat yapabilirsiniz.

## 2. Harici GitHub V5 Artifact Doğrulama (Orijinal Dosyayı Değiştirmez)
GitHub Actions Run #2'den indirilen `liyakat-snapshot-dist.zip` dosyasını yerelde (Windows PowerShell) güvenli biçimde doğrulayıp JSON rapor üretmek için:

```powershell
py collector/verify_artifact_stage5_4_1.py --artifact .\liyakat-snapshot-dist.zip --report .\stage5_4_1_verification_report.json
```

İmzalı manifest doğrulaması ve ayrı bir mutabakat çıktısı dosyası istenirse:

```powershell
py collector/verify_artifact_stage5_4_1.py --artifact .\liyakat-snapshot-dist.zip --report .\stage5_4_1_verification_report.json --reconciled-output .\liyakat_snapshot_v5_reconciled.json.gz --public-key-file .\liyakat_public_key.pem --require-signature
```

- Araç orijinal ZIP dosyasına ASLA yazmaz; çalışma öncesi ve sonrası SHA-256 değerini karşılaştırır.
- Zip-slip, zip-bomb, bozuk CRC ve gömülü özel anahtar/sır taraması uygular.
- Tüm Aşama 5.4.1 regresyon kontrollerini, önce/sonra sayılarını, kalan geçersiz/doğrulama bekleyen kayıtları ve 10.980 tarihsel yerleştirme kaydının SHA-256 bütünlüğünü raporlar.

### Windows PowerShell OpenSSL Kurulumu (İmza Doğrulaması İçin)
`--require-signature` kullanırken Windows'ta `openssl` komutu `PATH` üzerinde yoksa, **Git for Windows** ile gelen OpenSSL'i geçerli PowerShell oturumuna ekleyin:

```powershell
$env:PATH = "C:\Program Files\Git\usr\bin;$env:PATH"
openssl version
```

Alternatif olarak OpenSSL kurulu değilse `--require-signature` olmadan doğrulama çalıştırılabilir; bu durumda araç hash/bütünlük doğrulaması yapar ve rapor içinde `CHECKSUM_ONLY_NOT_AUTHENTICITY` bilgisini açıkça yazar. OpenSSL eksikliğinde araç artık anlaşılır bir yönlendirme hatası üretir.

## 3. Manifest ve Tarihsel Arşiv Doğrulama
Yayınlamadan önce eksik dosya, SHA-256 ve ECDSA P-256 imza doğrulamasını zorunlu çalıştırın:

```bash
python3 collector/manifest_verify.py \
  --manifest collector/data/dist/manifest.json \
  --dist-dir collector/data/dist \
  --require-signature
```

- Varsayılan olarak hem `liyakat_snapshot_v{N}.json.gz` hem de manifestte belirtilen `liyakat_historical_v5.json.gzbin` dosyasının diskte bulunması ve özetlerinin eşleşmesi zorunludur.
- Mevcut `LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM` ve `LIYAKAT_MANIFEST_PUBLIC_KEY_PEM` GitHub Secret'larına dokunulmaz, yeniden üretilmez ve repoya/ZIP'e eklenmez.

## 4. Geri Alma (Rollback) Prosedürü
1. `collector/data/liyakat_snapshot_v3.json.gz` yedek olarak korunur.
2. Önceki manifest `collector/data/dist/manifest.previous.json` olarak saklanır.
3. Bir sorun tespit edilirse yeni sürümü yayınlamayın; `--validate-only` modunda kalın.
4. Android tarafında Room `MIGRATION_9_10` veri kaybı olmadan (non-destructive) yalnızca varsayılan değerli yeni sütunlar ekler; aday profili, kayıtlı ilanlar ve 10.980 geçmiş yerleştirme kaydı korunur.
