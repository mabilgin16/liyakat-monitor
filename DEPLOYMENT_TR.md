# Liyakat Monitor — Aşama 5.3 Kurulum ve Doğrulama Kılavuzu

Bu paket mevcut `https://github.com/mabilgin16/liyakat-monitor` (`main`) deposunu **sıfırdan oluşturmadan** Aşama 5.3 sürümüne güncellemek için hazırlanmıştır.

## Güvenlik Uyarısı
- Mevcut `LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM` ve `LIYAKAT_MANIFEST_PUBLIC_KEY_PEM` GitHub Secrets değerlerini **değiştirmeyin, yeniden üretmeyin ve paylaşmayın**.
- Özel anahtarı hiçbir zaman depoya, ZIP dosyasına veya Android uygulamasına eklemeyin.

## 1. GitHub Actions Çalışma Modları
- Varsayılan mod: `validate_only` (Release yayımlamaz).
- Zamanlanmış `schedule:` bloğu sahibi onaylayana kadar yorum satırında kapalıdır.
- Tüm GitHub Actions adımları Node.js 24 uyumlu tam 40 karakterlik commit SHA ile sabitlenmiştir.

## 2. İlk GitHub Artifact Çıktısını Yerel Açık Anahtar ile Bağımsız Doğrulama
GitHub Actions üzerinden indirdiğiniz `liyakat-snapshot-dist.zip` arşivini kendi bilgisayarınızda açıp, yerel açık anahtarınız (`pub.pem`) ile doğrulamak için:

```bash
unzip liyakat-snapshot-dist.zip -d ./artifact_check
python3 collector/manifest_verify.py \
  --manifest ./artifact_check/manifest.json \
  --dist-dir ./artifact_check \
  --public-key-file /guvenli/yol/pub.pem \
  --require-signature \
  --expected-repo mabilgin16/liyakat-monitor \
  --min-version 3
```

Başarılı çıktı: `{"ok": true, "authenticityMode": "ECDSA_P256_VERIFIED", ...}`.
Geçmiş arşiv bütünlüğünü doğrulamak için ayrıca:

```bash
sha256sum ./artifact_check/liyakat_historical_v5.json.gzbin
# Beklenen: 405f138da326c593435c0d73875c252617860f1f7261d4b5bf825de48795b803
```

## 3. Yerel Test ve Dry-Run
```bash
PYTHONPATH=collector python3 -m unittest discover -s collector/tests -v
python3 collector/monitor_service.py --mode dry-run
```
