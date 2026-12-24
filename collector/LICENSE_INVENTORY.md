# Lisans Envanteri (Aşama 2.1)

| Bileşen | Kapsam | Lisans | Not |
|---|---|---|---|
| Python 3.11 Standart Kütüphane (`urllib`, `sqlite3`, `hashlib`, `gzip`, `json`, `re`, `struct`, `zlib`, `zoneinfo`, `unittest`) | Collector (sunucu/yerel) | PSF-2.0 | Ücretsiz, kamu yararı ve ticari kullanıma uygun |
| `collector/pure_pdf.py` (yerleşik saf Python PDF 1.7 ayrıştırıcısı) | Collector (sunucu/yerel) | Proje içi (PSF-2.0 bağımlılıksız) | Sıfır üçüncü taraf bağımlılık; 11/11 belge sayfa sayısı, 1.223 nitelik kodu (3001 dahil), 2.791 mezuniyet programı ve 18 sayfalık Genel Bilgiler kılavuzu için kullanılır |
| Ghostscript 9.55 (`gs -dSAFER -sDEVICE=txtwrite`) | Collector (yalnızca yerel CLI) | GNU AGPLv3 | Yalnızca geniş sütunlu ÖSYM TABLO-1/2/3 metin çıkarımında isteğe bağlı harici CLI olarak çağrılır; Android APK içine **dahil edilmez** |
| SQLite | Collector + Android Room | Public Domain | Sıfır lisans maliyeti |
| AndroidX Room / DataStore / Navigation / Compose | Android APK | Apache-2.0 | Aşama 1'den korundu |
| Plus Jakarta Sans / Inter TTF | Android APK | SIL OFL 1.1 | Yerel olarak paketlendi |

## Ghostscript AGPLv3 ve Alternatif Değerlendirme Notu

- **Mevcut durum:** `collector/pure_pdf.py` (saf Python standart kütüphanesi, sıfır ek lisans yükümlülüğü) nitelik kodlarını (3001 dahil 1.223 kod), 11/11 PDF'in gerçek sayfa sayılarını, 2.791 mezuniyet programını ve 18 sayfalık Genel Bilgiler kılavuzunu tamamen AGPLv3 olmadan ayrıştırır. Ghostscript 9.55 yalnızca geniş sütunlu TABLO-1/2/3 metin düzeni için harici CLI olarak kullanılmaktadır ve Android APK'ya **paketli değildir**.
- **AGPLv3 yükümlülük değerlendirmesi:** Bir yazılımın Ghostscript'i harici süreç (CLI) olarak çağırması, tüm dağıtım/barındırma senaryolarında AGPLv3 yükümlülüklerini **otomatik olarak ortadan kaldırmaz**. İleride toplama aracı bir ağ hizmeti veya birleşik dağıtım olarak sunulacaksa, Ghostscript yerine **MIT/BSD/Apache-2.0** lisanslı bir PDF ayrıştırıcı (ör. `pypdf` [BSD-3-Clause], `pdfminer.six` [MIT], `pdfplumber` [MIT]) veya `pure_pdf.py` tabanlı geniş tablo düzeni çıkarıcısı tercih edilmelidir.
- **Poppler / PyMuPDF değerlendirmesi:** Poppler (`pdftotext`) GPLv2/v3, PyMuPDF (`fitz`) AGPLv3 lisanslıdır; bu nedenle mevcut ortamda ikisi de eklenmemiştir.
