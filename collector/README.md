# Liyakat Collector (Aşama 2 — Bağımsız Python Veri Toplama Servisi)

Bu servis Android APK'sından tamamen ayrı çalışır; her mobil cihazın resmî siteleri ayrı ayrı taramasını önler.

## Mimari Özeti
- **Çalışma ortamı:** Python 3.11+ (yalnızca standart kütüphane — harici pip paketi gerekmez) + sistem `gs` (Ghostscript, `-dSAFER` korumalı `txtwrite` cihazı).
- **Depolama:** Yerel SQLite (`collector/data/liyakat_collector.db`).
- **Çıktı:** Android uygulamasının doğrudan içe aktarabildiği sürümlü JSON ve sıkıştırılmış `.json.gz` anlık görüntüleri (snapshot).
- **Maliyet:** 0 TL (ücretli API, LLM veya sürekli açık ücretli sunucu gerekmez).

## Komutlar

```bash
# Tüm 16 resmî kaynağı denetle (yalnızca izin verilen kamusal erişim)
python3 -m collector.cli audit --out collector/data/source_audit.json

# ÖSYM merkezî yerleştirme sayfasını keşfet, belgeleri indir, ayrıştır ve uzlaştır
python3 -m collector.cli collect-osym \
  --url "https://osym.gov.tr/kpss-20262-bazi-kamu-kurum-ve-kuruluslarinin-kadro-ve-pozisyonlarina-yerlestirme-yapmak-icin-tercih-kilavuzu-ve-tablolar" \
  --period "KPSS-2026/2" \
  --db collector/data/liyakat_collector.db \
  --pdf-dir collector/data/pdfs \
  --report collector/data/osym_reconciliation.json

# Doğrulama ve Android uyumlu anlık görüntü dışa aktarımı
python3 -m collector.cli validate --db collector/data/liyakat_collector.db
python3 -m collector.cli export --db collector/data/liyakat_collector.db --out collector/data/liyakat_snapshot_v1.json

# Otomatik testler
python3 -m unittest discover -s collector/tests -v
```

## Ücretsiz Barındırma / Zamanlanmış Çalıştırma Değerlendirmesi
- **GitHub Actions (cron ~60 dk):** Kamuya açık depoda ücretsiz kota sağlar; ancak kesintisiz çalışma garantisi yoktur ve resmî sitelerin erişim politikaları tek tek doğrulanmalıdır.
- **Cloudflare R2 / GitHub Releases statik snapshot yayını:** İstemciler yalnızca doğrulanmış JSON/gzip dosyasını indirir; yüksek bant genişliği maliyeti oluşmaz.
- **Önemli:** Aşama 2 kapsamında hiçbir harici bulut altyapısı veya tekrarlayan üretim görevi etkinleştirilmemiştir.
