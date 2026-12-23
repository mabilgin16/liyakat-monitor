# Liyakat Monitor — Türkçe Kurulum ve Güvenli Yayın Rehberi (Aşama 5.2 Final)

## 1. ECDSA P-256 İmza Anahtarı Çiftini Yerel Bilgisayarınızda Üretin
Özel anahtarı (`priv.pem`) **ASLA** GitHub deposuna, sohbete, ZIP paketine veya Android uygulamasına koymayın.

```bash
openssl ecparam -name prime256v1 -genkey -noout -out priv.pem
openssl ec -in priv.pem -pubout -out pub.pem
base64 -w 0 pub.pem > pub.b64
```

## 2. GitHub Secrets Tanımlayın (`mabilgin16/liyakat-monitor`)
Depo ayarları → **Secrets and variables → Actions** altında:
- **Secret:** `LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM` → `priv.pem` dosyasının tam içeriği
- **Variable (isteğe bağlı, yayın açılacağı zaman):** `LIYAKAT_AUTO_PUBLISH_ENABLED` → `true`

Not: Üretim modunda iş akışı `--require-signing-key` parametresiyle çalışır. `LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM` tanımlı değilse yayın güvenli şekilde reddedilir. Otomatik zamanlama (`# schedule:`) sahip onaylayana kadar kapalıdır.

## 3. Android / AI Studio Secrets Tanımlayın
AI Studio **Secrets** panelinde yalnızca **açık anahtarı** tanımlayın:
- `LIYAKAT_MANIFEST_PUBLIC_KEY_B64` → `pub.b64` dosyasının tek satırlık Base64 değeri
- `LIYAKAT_MANIFEST_URL` → `https://github.com/mabilgin16/liyakat-monitor/releases/latest/download/manifest.json` (isteğe bağlı; varsayılan değer de aynıdır)

Android sürüm (`release`) derlemeleri eksik veya geçersiz imzayı her zaman reddeder. **Özel anahtarı Android uygulamasına ASLA koymayın.**

## 4. Dahil Edilen 5 Yıllık Doğrulanmış Geçmiş Arşivi
- Dosya: `collector/data/liyakat_historical_v5.json.gzbin`
- Kapsam: `KPSS-2022/1` – `KPSS-2026/1` (9 ardışık ÖSYM merkezî yerleştirme dönemi)
- Toplam kayıt: **10.980** (33 boş kalan kontenjan `null` olarak korunmuştur)
- `KPSS-2026/2` yerleştirme sonuçları henüz yayımlanmamıştır; sahte veri içermez.
- Kişisel veri (ad-soyad, TCKN, aday listesi) içermez.

## 5. Sıfır Maliyet ve Gizlilik
- GitHub Actions genel (public) depoda ücretsiz kota kullanır.
- Ücretli API, veritabanı, LLM veya bulut faturalandırması gerektirmez.
- Aday profilleri ve tercih listeleri yalnızca cihaz üzerinde (yerel Room / DataStore) saklanır.
