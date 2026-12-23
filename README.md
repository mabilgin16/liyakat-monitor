# Liyakat Monitor (Bağımsız Resmî Kamu İlanı İzleme Paketi — Aşama 5.2 Final)

Bu depo Android kaynak kodundan tamamen bağımsızdır. Yalnızca herkese açık HTTPS resmî Türk kamu kaynaklarını koşullu HTTP (`ETag`/`Last-Modified`/`SHA-256`) ve sıkı TLS ile izler, doğrulanmış anlık görüntü (`.json.gz`), 5 yıllık doğrulanmış geçmiş atama arşivi (`liyakat_historical_v5.json.gzbin` — 9 dönem, 10.980 kayıt) ve **ECDSA P-256 (`SHA256withECDSA`)** imzalı `manifest.json` üretir.

- Sıfır harici Python (PyPI) bağımlılığı (`python3` 3.11+ standart kütüphane + sistem `openssl`).
- Sıfır kişisel veri (aday profilleri, TCKN veya sağlık bilgileri sunucuya gönderilmez).
- Sıfır ücretli API / faturalandırma.
- Otomatik zamanlanmış yayın (`schedule:`) varsayılan olarak **kapalıdır**.
- Üretim yayınları `--require-signing-key` ile özel imza anahtarı olmadan güvenli şekilde durur.

Kurulum ve anahtar üretimi adımları için `DEPLOYMENT_TR.md` dosyasına bakın.

```bash
# Testler
PYTHONPATH=collector python3 -m unittest discover -s collector/tests -v

# Dry-run (ağ çağrısı yapmaz)
PYTHONPATH=collector python3 collector/monitor_service.py --mode dry-run

# Gerçek toplama (yalnızca izinli resmî HTTPS uç noktaları)
PYTHONPATH=collector python3 collector/monitor_service.py --mode collect --force

# İmzalı yayın bildirimi (üretimde imza anahtarı zorunludur)
PYTHONPATH=collector python3 collector/publish_snapshot.py --repository mabilgin16/liyakat-monitor --require-signing-key
```
