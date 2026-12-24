"""Aşama 5.4.1: Evrensel, kanıta dayalı kamu alımı sınıflandırma ve kampanya yaşam döngüsü modülü.

Ayrıştırılan bağımsız boyutlar:
- `institution`: Normalize edilmiş resmi kurum adı ve kanonik kimlik (`institution_id`).
- `occupation`: Pozisyon/meslek/unvan adı (sivil işçi, mühendis, polis vb.).
- `employment_type`: İstihdam türü (`CIVIL_SERVANT`, `CONTRACTED_PUBLIC_PERSONNEL`,
  `PUBLIC_PERMANENT_WORKER`, `PUBLIC_TEMPORARY_WORKER`, `MUNICIPAL_COMPANY_WORKER`,
  `POLICE_RECRUITMENT`, `MILITARY_RECRUITMENT`, `OTHER_SPECIALIZED_RECRUITMENT`, `UNKNOWN`).
- `recruitment_method`: Alım/seçme yöntemi (`CENTRAL_PLACEMENT`, `LOTTERY_BASED`,
  `ORAL_EXAM`, `WRITTEN_AND_ORAL_EXAM`, `SCORE_RANKING`, `INTERVIEW_AND_PHYSICAL`, `UNKNOWN`).
- `announcement_event`: Duyuru olayı (`ORIGINAL_RECRUITMENT`, `AMENDMENT`,
  `DEADLINE_EXTENSION`, `DOCUMENT_SUBMISSION`, `LOTTERY_ANNOUNCEMENT`, `LOTTERY_RESULT`,
  `EXAMINATION_ANNOUNCEMENT`, `EXAMINATION_RESULT`, `FINAL_PLACEMENT_RESULT`,
  `UNRELATED_NEWS`, `GENERAL_INFORMATION`, `UNKNOWN`).
- `campaign_state`: Kampanya yaşam döngüsü (`UPCOMING`, `APPLICATION_OPEN`,
  `APPLICATION_CLOSED`, `SUSPENDED`, `CANCELLED`, `REVIEW_REQUIRED`).

Kesin kurallar:
- EGM, MSB, Jandarma, Sahil Güvenlik gibi kurumların SİVİL alımları (`sürekli işçi`,
  `daimi işçi`, `geçici işçi`, `4857`, `sözleşmeli personel`, sivil `memur`)
  ASLA `POLICE_RECRUITMENT` veya `MILITARY_RECRUITMENT` olarak sınıflandırılmaz!
- Yayın tarihinden başvuru tarihi TÜRETİLMEZ. Başlangıç/bitiş tarihi bilinmeyen
  ilanlar `REVIEW_REQUIRED` olarak işaretlenir; aktif fırsat olarak gösterilmez.
- Kura, sınav, mülakat, evrak teslim, sonuç, düzeltme, süre uzatımı ve haberler
  yeni açık alım fırsatı oluşturmaz.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone, timedelta
from typing import Any

ISTANBUL_TZ = timezone(timedelta(hours=3))

EMPLOYMENT_TYPES = (
    "CIVIL_SERVANT",
    "CONTRACTED_PUBLIC_PERSONNEL",
    "PUBLIC_PERMANENT_WORKER",
    "PUBLIC_TEMPORARY_WORKER",
    "MUNICIPAL_COMPANY_WORKER",
    "POLICE_RECRUITMENT",
    "MILITARY_RECRUITMENT",
    "OTHER_SPECIALIZED_RECRUITMENT",
    "UNKNOWN",
)

RECRUITMENT_METHODS = (
    "CENTRAL_PLACEMENT",
    "LOTTERY_BASED",
    "ORAL_EXAM",
    "WRITTEN_AND_ORAL_EXAM",
    "SCORE_RANKING",
    "INTERVIEW_AND_PHYSICAL",
    "UNKNOWN",
)

ANNOUNCEMENT_EVENTS = (
    "ORIGINAL_RECRUITMENT",
    "AMENDMENT",
    "DEADLINE_EXTENSION",
    "DOCUMENT_SUBMISSION",
    "LOTTERY_ANNOUNCEMENT",
    "LOTTERY_RESULT",
    "EXAMINATION_ANNOUNCEMENT",
    "EXAMINATION_RESULT",
    "FINAL_PLACEMENT_RESULT",
    "UNRELATED_NEWS",
    "GENERAL_INFORMATION",
    "UNKNOWN",
)

CAMPAIGN_STATES = (
    "UPCOMING",
    "APPLICATION_OPEN",
    "APPLICATION_CLOSED",
    "SUSPENDED",
    "CANCELLED",
    "REVIEW_REQUIRED",
)

FOLLOW_UP_EVENTS = frozenset({
    "AMENDMENT",
    "DEADLINE_EXTENSION",
    "DOCUMENT_SUBMISSION",
    "LOTTERY_ANNOUNCEMENT",
    "LOTTERY_RESULT",
    "EXAMINATION_ANNOUNCEMENT",
    "EXAMINATION_RESULT",
    "FINAL_PLACEMENT_RESULT",
})

EXCLUDED_NON_RECRUITMENT_EVENTS = frozenset({
    "UNRELATED_NEWS",
    "GENERAL_INFORMATION",
})

LEGACY_TYPE_TO_EVENT = {
    "NEW_RECRUITMENT": "ORIGINAL_RECRUITMENT",
    "APPLICATION_OPEN": "ORIGINAL_RECRUITMENT",
    "APPLICATION_UPCOMING": "ORIGINAL_RECRUITMENT",
    "APPLICATION_CLOSED": "ORIGINAL_RECRUITMENT",
    "CORRECTION_NOTICE": "AMENDMENT",
    "DEADLINE_EXTENSION": "DEADLINE_EXTENSION",
    "DOCUMENT_SUBMISSION_NOTICE": "DOCUMENT_SUBMISSION",
    "LOTTERY_ANNOUNCEMENT": "LOTTERY_ANNOUNCEMENT",
    "LOTTERY_RESULTS": "LOTTERY_RESULT",
    "EXAM_ANNOUNCEMENT": "EXAMINATION_ANNOUNCEMENT",
    "INTERVIEW_ANNOUNCEMENT": "EXAMINATION_ANNOUNCEMENT",
    "EXAM_RESULTS": "EXAMINATION_RESULT",
    "INTERVIEW_RESULTS": "EXAMINATION_RESULT",
    "APPLICATION_RESULTS": "EXAMINATION_RESULT",
    "FINAL_PLACEMENT_RESULTS": "FINAL_PLACEMENT_RESULT",
    "RESERVE_CANDIDATE_NOTICE": "FINAL_PLACEMENT_RESULT",
    "APPLICATION_CANCELLED": "AMENDMENT",
    "UNRELATED_NEWS": "UNRELATED_NEWS",
    "GENERAL_INFORMATION": "GENERAL_INFORMATION",
    "UNKNOWN_REVIEW_REQUIRED": "UNKNOWN",
}

EVENT_TO_LEGACY_TYPE = {
    "ORIGINAL_RECRUITMENT": "NEW_RECRUITMENT",
    "AMENDMENT": "CORRECTION_NOTICE",
    "DEADLINE_EXTENSION": "DEADLINE_EXTENSION",
    "DOCUMENT_SUBMISSION": "DOCUMENT_SUBMISSION_NOTICE",
    "LOTTERY_ANNOUNCEMENT": "LOTTERY_ANNOUNCEMENT",
    "LOTTERY_RESULT": "LOTTERY_RESULTS",
    "EXAMINATION_ANNOUNCEMENT": "EXAM_ANNOUNCEMENT",
    "EXAMINATION_RESULT": "EXAM_RESULTS",
    "FINAL_PLACEMENT_RESULT": "FINAL_PLACEMENT_RESULTS",
    "UNRELATED_NEWS": "UNRELATED_NEWS",
    "GENERAL_INFORMATION": "GENERAL_INFORMATION",
    "UNKNOWN": "UNKNOWN_REVIEW_REQUIRED",
}


def tr_lower(raw: str) -> str:
    return (raw or "").replace("İ", "i").replace("I", "ı").lower()


def normalize_institution(raw_name: str, source_id: str = "") -> tuple[str, str]:
    """(institution_id, canonical_name) döndürür."""
    low = tr_lower(raw_name or "").strip()
    sid = (source_id or "").strip().lower()

    mappings = [
        (("emniyet genel", "egm"), "egm", "Emniyet Genel Müdürlüğü"),
        (("polis akademisi",), "pa", "Polis Akademisi"),
        (("jandarma",), "jandarma", "Jandarma Genel Komutanlığı"),
        (("sahil güvenlik",), "sgk_sahil", "Sahil Güvenlik Komutanlığı"),
        (("milli savunma", "millî savunma", "msb"), "msb", "Millî Savunma Bakanlığı"),
        (("sağlık bakanlığı", "saglik bakanligi", "yhgm"), "saglik", "T.C. Sağlık Bakanlığı"),
        (("ceza ve tevkifevleri", "cte"), "cte", "Ceza ve Tevkifevleri Genel Müdürlüğü"),
        (("adalet bakanlığı", "adalet bakanligi", "pgm.adalet"), "adalet", "T.C. Adalet Bakanlığı"),
        (("ösym", "osym"), "osym", "ÖSYM"),
        (("işkur", "iskur", "türkiye iş kurumu"), "iskur", "İŞKUR"),
        (("yükseköğretim kurulu", "yök", "yok"), "yok", "Yükseköğretim Kurulu (YÖK)"),
        (("hazine ve maliye",), "hmb", "Hazine ve Maliye Bakanlığı"),
        (("tarım ve orman",), "tarim", "Tarım ve Orman Bakanlığı"),
        (("içişleri bakanlığı", "icisleri"), "icisleri", "T.C. İçişleri Bakanlığı"),
        (("gençlik ve spor",), "gsb", "Gençlik ve Spor Bakanlığı"),
        (("aile ve sosyal",), "aile", "Aile ve Sosyal Hizmetler Bakanlığı"),
        (("çevre, şehircilik", "cevre"), "csb", "Çevre, Şehircilik ve İklim Değişikliği Bakanlığı"),
        (("ulaştırma ve altyapı",), "uab", "Ulaştırma ve Altyapı Bakanlığı"),
        (("milli eğitim", "millî eğitim", "meb"), "meb", "Millî Eğitim Bakanlığı"),
        (("sgk", "sosyal güvenlik kurumu"), "sgk", "Sosyal Güvenlik Kurumu"),
        (("dsİ", "dsi", "devlet su işleri"), "dsi", "Devlet Su İşleri Genel Müdürlüğü"),
        (("kgm", "karayolları genel"), "kgm", "Karayolları Genel Müdürlüğü"),
        (("tcdd", "devlet demiryolları"), "tcdd", "TCDD"),
        (("ptt",), "ptt", "PTT A.Ş."),
        (("gİb", "gib", "gelir idaresi"), "gib", "Gelir İdaresi Başkanlığı"),
        (("afad", "afet ve acil"), "afad", "AFAD"),
        (("ticaret bakanlığı",), "ticaret", "T.C. Ticaret Bakanlığı"),
    ]
    for keys, cid, cname in mappings:
        if any(k in low for k in keys):
            return cid, cname

    sid_map = {
        "osym": ("osym", "ÖSYM"),
        "saglik": ("saglik", "T.C. Sağlık Bakanlığı"),
        "egm": ("egm", "Emniyet Genel Müdürlüğü"),
        "pa": ("pa", "Polis Akademisi"),
        "cte": ("cte", "Ceza ve Tevkifevleri Genel Müdürlüğü"),
        "adalet": ("adalet", "T.C. Adalet Bakanlığı"),
        "iskur": ("iskur", "İŞKUR"),
        "yok": ("yok", "Yükseköğretim Kurulu (YÖK)"),
        "msb": ("msb", "Millî Savunma Bakanlığı"),
        "jandarma": ("jandarma", "Jandarma Genel Komutanlığı"),
        "sg": ("sgk_sahil", "Sahil Güvenlik Komutanlığı"),
    }
    if sid in sid_map:
        return sid_map[sid]

    clean_id = re.sub(r"[^a-z0-9]+", "_", tr_lower(raw_name or sid or "unknown").translate(
        str.maketrans("çğıöşü", "cgiosu")
    )).strip("_") or "unknown"
    return clean_id[:48], (raw_name or "Resmî Kamu Kurumu").strip()


# --- Unrelated news & institutional non-recruitment ---
_UNRELATED_RE = re.compile(
    r"(başsağlığı|bassagligi|taziye|cenaze|vefat|son\s+yolculuğuna|defnedildi|"
    r"rahmet\s+diliyoruz|allah'tan\s+rahmet|merhum\b|merhume\b|"
    r"ziyaret\s+etti|çalıştay|sempozyum|konferans|toplantı\s+yapıldı|"
    r"kutlama\s+mesaj|bayram\s+mesaj|doğrudan\s+temin|mal\s+alım|yapım\s+işi|"
    r"ihale\s+ilan|ihale\s+sonuç|satın\s+alma|araç\s+kiralama|ekipman\s+alım|"
    r"operasyon\w*\s+sonuç|ele\s+geçirildi|gözaltına\s+alındı)",
    re.I,
)
_INTERNAL_ONLY_RE = re.compile(
    r"(görevde\s+yükselme|unvan\s+değişikliği|kurum\s+içi\s+atama|yer\s+değiştirme\s+kurası|"
    r"tayin\s+duyurusu|naklen\s+atama|isteğe\s+bağlı\s+yer\s+değiştirme|"
    r"mazeret\s+(?:atama|kurası)|il\s+içi\s+atama|il\s+dışı\s+atama|"
    r"sözleşmeli\s+personel\s+kuraları)",
    re.I,
)
_CANCELLED_RE = re.compile(
    r"(ilanın\s+iptal|alımın\s+iptal|sınavın\s+iptal|yerleştirmenin\s+iptal|"
    r"\biptal\s+edilmiştir\b|\biptal\s+duyurusu\b)",
    re.I,
)
_SUSPENDED_RE = re.compile(
    r"(askıya\s+alın|ertelendi|ertelenmesine|durduruldu|yürütmesi\s+durdurul)",
    re.I,
)
_DEADLINE_EXT_RE = re.compile(
    r"(süre(?:si|nin|lerin)?\s+uzat|süre\s+uzatım|tercih\s+süre.{0,25}uzat|"
    r"başvuru\s+süre.{0,25}uzat|ek\s+süre\s+veril|tarihine\s+kadar\s+uzat)",
    re.I,
)
_AMENDMENT_RE = re.compile(
    r"(düzeltme\s+(?:ilan|duyuru)|zeyilname|revize\s+(?:ilan|duyuru|kılavuz)|"
    r"değişiklik\s+duyurusu|hata\s+düzeltme)",
    re.I,
)
_DOC_SUB_RE = re.compile(
    r"(evrak\s+teslim|belge\s+teslim|atamaya\s+esas\s+belge|istenilen\s+belge|"
    r"göreve\s+başlama\s+için\s+gerekli)",
    re.I,
)
_LOTTERY_RESULT_RE = re.compile(
    r"(kura\s+sonuç|kura\s+sonucu|noter\s+kura.{0,20}sonuç|kura\s+çekim.{0,20}sonuç)",
    re.I,
)
_LOTTERY_ANN_RE = re.compile(
    r"(noter\s+kurası|kura\s+hakkında|kura\s+duyuru|kura\s+çekim|kura\s+çekiliş|"
    r"kura\s+tarih|kura\s+yeri|kura\s+takvim|kurası\s+hakkında)",
    re.I,
)
_FINAL_PLACEMENT_RE = re.compile(
    r"(yerleştirme\s+sonuç|yerleştirme\s+sonucu|nihai\s+başarı\s+liste|"
    r"kesin\s+yerleştirme|ataması\s+yapılan|göreve\s+başlama\s+duyurusu)",
    re.I,
)
_EXAM_RESULT_RE = re.compile(
    r"(sınav\s+sonuç|sınav\s+sonucu|mülakat\s+sonuç|değerlendirme\s+sonuç|"
    r"alım[ıi]?\s+sonucu|sonuçları\s+açıklandı|sonucu\s+açıklandı|itiraz\s+sonuç)",
    re.I,
)
_EXAM_ANN_RE = re.compile(
    r"(sözlü\s*(?:/\s*uygulamalı\s*)?sınav\s*(?:tarih|duyuru|takvim|yeri)|"
    r"mülakat\s+(?:tarih|duyuru|takvim|yeri)|"
    r"sözlü\s*(?:/\s*uygulamalı\s*)?sınava\s+girmeye\s+hak\s+kazanan|"
    r"uygulamalı\s+sınava\s+girmeye\s+hak\s+kazanan|"
    r"mülakata\s+girmeye\s+hak\s+kazanan|"
    r"sınava\s+girmeye\s+hak\s+kazanan|"
    r"sınav\s+(?:tarih|takvim|giriş\s+belge|yeri)|uygulamalı\s+sınav\s+(?:tarih|duyuru))",
    re.I,
)
_GENERIC_INFO_PAGE_RE = re.compile(
    r"(^(?:personel\s+temini|personel\s+temin|personel\s+başkanlığı|duyurular|ilanlar|"
    r"sınavlar|başvuru\s+bilgileri|genel\s+bilgiler|sıkça\s+sorulan\s+sorular|sss|"
    r"kurumdışı\s+kamu\s+işçi\s+alım\s+ilanları|kamu\s+memur\s+alım\s+ilanları|"
    r"sahil\s+güvenlik\s+komutanlığı\s+personel\s+temini|personel\s+temin\s+faaliyetleri|"
    r"temin\s+ve\s+alım\s+işlemleri|kariyer\s+ve\s+personel|insan\s+kaynakları|"
    r"sürekli\s+işçi\s+alımı\s+hakkında\s+genel\s+bilgi|"
    r"sözleşmeli\s+personel\s+hakkında\s+bilgilendirme|"
    r"bilgilendirme\s+sayfası|başvuru\s+rehberi|nasıl\s+başvuru\s+yapılır)$|"
    r"sıkça\s+sorulan\s+sorular|\bsss\b|genel\s+bilgilendirme|hakkında\s+genel\s+bilgi|tanıtım\s+broşür|"
    r"mevzuat\s+ve\s+yönetmelik|hizmet\s+standartları|iletişim\s+bilgileri)",
    re.I,
)
_ORIGINAL_RECRUITMENT_RE = re.compile(
    r"(personel\s+alım|mühendis\s+alım|bilişim\s+personeli|memur\s+alım|"
    r"muhasebeci\s+alım|alım\s+sınavı\s+duyuru|münhal\s+kadro|"
    r"sürekli\s+işçi\s+alım|daimi\s+işçi\s+alım|geçici\s+işçi\s+alım|işçi\s+alım|"
    r"sözleşmeli\s+personel\s+(?:alım|ilan|tercih\s+kılavuz)|kpss-\d{4}/\d|"
    r"tercih\s+kılavuzu|açıktan\s+atama|uzman\s+yardımcılığı|öğretim\s+(?:üyesi|elemanı)|"
    r"pomem|pmyo|paem|bekçi\s+alım|subay\s+temin|astsubay\s+temin|uzman\s+erbaş|sözleşmeli\s+er|"
    r"infaz\s+ve\s+koruma|gümrük\s+muhafaza|ek\s+yerleştirme|kadro\s+ve\s+pozisyonlarına\s+yerleştirme)",
    re.I,
)


def classify_announcement_event(title: str, body_snippet: str = "") -> str:
    low_t = tr_lower(title or "").strip()
    low_b = tr_lower((body_snippet or "")[:600])

    if not low_t:
        return "UNKNOWN"
    if _UNRELATED_RE.search(low_t):
        return "UNRELATED_NEWS"
    if _INTERNAL_ONLY_RE.search(low_t):
        # Gerçek dış alım kelimesi yoksa kurum içi/kura duyurusudur
        if not re.search(r"(\d+\s+sürekli\s+işçi|açıktan\s+atama)", low_t):
            return "GENERAL_INFORMATION"
    if _DEADLINE_EXT_RE.search(low_t):
        return "DEADLINE_EXTENSION"
    if _AMENDMENT_RE.search(low_t) or _CANCELLED_RE.search(low_t):
        return "AMENDMENT"
    if _DOC_SUB_RE.search(low_t):
        return "DOCUMENT_SUBMISSION"
    if _LOTTERY_RESULT_RE.search(low_t):
        return "LOTTERY_RESULT"
    if _LOTTERY_ANN_RE.search(low_t):
        return "LOTTERY_ANNOUNCEMENT"
    if _FINAL_PLACEMENT_RE.search(low_t):
        return "FINAL_PLACEMENT_RESULT"
    if _EXAM_RESULT_RE.search(low_t):
        return "EXAMINATION_RESULT"
    if _EXAM_ANN_RE.search(low_t):
        return "EXAMINATION_ANNOUNCEMENT"
    if _GENERIC_INFO_PAGE_RE.search(low_t.rstrip(" .…:")):
        if not re.search(r"(20\d{2}|kpss-\d{4}/\d|\b\d+\s+(?:sürekli|daimi|geçici|sözleşmeli|memur|mühendis|personel))", low_t):
            return "GENERAL_INFORMATION"
    if _ORIGINAL_RECRUITMENT_RE.search(low_t):
        return "ORIGINAL_RECRUITMENT"
    if any(k in low_b for k in ("başsağlığı dileriz", "cenaze namazı", "vefat etmiştir", "son yolculuğuna uğurlandı")):
        return "UNRELATED_NEWS"
    return "UNKNOWN"


def classify_unresolved_bucket(title: str, url: str = "", event: str = "", emp_type: str = "") -> tuple[str, str]:
    """
    Çözümlenmemiş (REVIEW_REQUIRED) duyuruyu şeffaf bir alt kategoriye ve Türkçe gerekçeye ayırır.
    Gerçek alım olaylarını silmez ve doğrulanmamış kayıtları zorla doğrulanmış duruma getirmez.
    """
    low_t = tr_lower(title or "").strip()
    low_u = tr_lower(url or "").strip()
    if event == "EXAMINATION_ANNOUNCEMENT":
        return "EXAMINATION_OR_INTERVIEW_ANNOUNCEMENT", "Sınav/sözlü sınav/mülakat çağrısı veya takvimi; yeni alım kampanyası değildir, başvuru tarihleri ayrıca doğrulanmadı."
    if event == "EXAMINATION_RESULT":
        return "RECRUITMENT_RESULT", "Sınav/başvuru değerlendirme sonucu; yeni kontenjan oluşturmaz."
    if event in ("LOTTERY_ANNOUNCEMENT", "LOTTERY_RESULT"):
        return "LOTTERY_FOLLOW_UP", "Noter kurası takip duyurusu/sonucu; yeni kontenjan oluşturmaz."
    if event == "FINAL_PLACEMENT_RESULT":
        return "RECRUITMENT_RESULT", "Nihai yerleştirme sonucu; yeni kontenjan oluşturmaz."
    if event == "GENERAL_INFORMATION" or _GENERIC_INFO_PAGE_RE.search(low_t.rstrip(" .…:")):
        return "GENERAL_INFO_OR_PORTAL_PAGE", "Genel kurumsal bilgilendirme veya kalıcı personel temin portalı sayfası; tekil alım kampanyası değildir."
    if re.search(r"/(?:personel-temini|personel-temin|duyurular|ilanlar|kurumdisi-kamu-isci-alim-ilanlari)/?$", low_u) or "acikisilanara" in low_u or "sürekli açık" in low_t:
        return "PERMANENT_RECRUITMENT_INFO_PAGE", "Kalıcı kurumsal alım/duyuru liste URL'si; tekil kampanya ve son başvuru tarihi içermiyor."
    if event == "UNRELATED_NEWS":
        return "UNRELATED_NEWS", "İlgisiz haber, taziye, ihale veya kurum içi duyuru."
    if event == "ORIGINAL_RECRUITMENT":
        return "MISSING_VERIFIED_APPLICATION_DATES", "Gerçek alım/sınav duyurusu olabilir ancak resmi başvuru başlangıç/bitiş tarihleri ve kota henüz tam doğrulanmadı (güvenlik gereği REVIEW_REQUIRED)."
    return "UNCLASSIFIED_REVIEW_REQUIRED", "Mevcut deterministik kurallar yeterli kanıt bulamadı; manuel inceleme gerekiyor."


def classify_employment_type(
    institution: str,
    title: str,
    body_snippet: str = "",
    occupation: str = "",
    legal_basis: str = "",
) -> str:
    """Kurum adından bağımsız olarak sivil işçi/memur/sözleşmeli ile polis/asker alımlarını kesin ayırır."""
    low = tr_lower(f"{title} {occupation} {legal_basis} {(body_snippet or '')[:500]}")
    low_inst = tr_lower(institution or "")

    # 1. ÖNCE açık sivil işçi/belediye şirketi/memur/sözleşmeli kanıtlarını kontrol et!
    #    (EGM/MSB/Jandarma sivil işçi alımları bu nedenle ASLA POLICE/MILITARY olmaz!)
    if re.search(r"(belediye\s+(?:iştirak|şirket)|bel\.\s*aş|kamu\s+şirket|personel\s+a\.ş|büyükşehir.{0,20}şirket)", low):
        return "MUNICIPAL_COMPANY_WORKER"
    if re.search(r"(sürekli\s+işçi|daimi\s+işçi|4857\s+sayılı\s+iş\s+kanun)", low):
        return "PUBLIC_PERMANENT_WORKER"
    if re.search(r"(geçici\s+işçi|mevsimlik\s+işçi|typ\b|iup\b)", low):
        return "PUBLIC_TEMPORARY_WORKER"
    if re.search(r"(sözleşmeli\s+(?:personel|mühendis|bilişim|sağlık|destek|büro)|4/b\b|375\s+sayılı\s+khk\s+ek\s+6)", low):
        return "CONTRACTED_PUBLIC_PERSONNEL"
    if re.search(r"(sivil\s+memur|657\s+sayılı.{0,25}4/a|kadrolu\s+memur|açıktan\s+atama|merkezi\s+yerleştirme|kpss-\d{4}/[12])", low):
        return "CIVIL_SERVANT"

    # 2. Yalnızca açık üniformalı polis/asker kanıtı varsa POLICE_RECRUITMENT / MILITARY_RECRUITMENT
    if re.search(r"(pomem|pmyo|paem|polis\s+memuru|çarşı\s+ve\s+mahalle\s+bekçi|komiser\s+yardımcı|bekçi\s+alım)", low):
        return "POLICE_RECRUITMENT"
    if re.search(r"(subay\s+temin|astsubay\s+temin|uzman\s+erbaş|sözleşmeli\s+er\b|msü\b|milli\s+savunma\s+üniversite|jandarma\s+uzman|sahil\s+güvenlik\s+uzman|askeri\s+öğrenci)", low):
        return "MILITARY_RECRUITMENT"

    # 3. Diğer özel nitelikli alımlar
    if re.search(r"(infaz\s+ve\s+koruma|gümrük\s+muhafaza|hakim|savcı|öğretim\s+(?:üyesi|elemanı)|araştırma\s+görevlisi|uzman\s+yardımcılığı|müfettiş\s+yardımcılığı|denetçi\s+yardımcılığı|münhal\s+kadro)", low):
        return "OTHER_SPECIALIZED_RECRUITMENT"
    if re.search(r"(\bmemur\b|\bşef\b|\bv\.h\.k\.i\b|\bvhki\b|\btekniker\b|\bteknisyen\b|\bmuhasebeci\b)", low) and "emniyet" not in low_inst:
        return "CIVIL_SERVANT"
    if re.search(r"(\bişçi\b|\btemizlik\s+görevlisi\b|\bgüvenlik\s+görevlisi\b)", low):
        return "PUBLIC_PERMANENT_WORKER"
    return "UNKNOWN"


def classify_recruitment_method(title: str, body_snippet: str = "") -> str:
    low = tr_lower(f"{title} {(body_snippet or '')[:500]}")
    if re.search(r"(kpss-\d{4}/[12]|merkezi\s+yerleştirme|ösym.{0,30}tercih\s+kılavuzu)", low):
        return "CENTRAL_PLACEMENT"
    if re.search(r"(noter\s+kurası|kura\s+ile|kura\s+yöntemi|doğrudan\s+kura|işkur\s+aracılığıyla.{0,40}işçi)", low):
        return "LOTTERY_BASED"
    if re.search(r"(fiziki\s+yeterlilik|parkur|spor\s+mülakat|pomem|pmyo|paem|bekçi|uzman\s+erbaş|sözleşmeli\s+er)", low):
        return "INTERVIEW_AND_PHYSICAL"
    if re.search(r"(yazılı\s+ve\s+sözlü|yazılı\s+sınav.{0,30}sözlü)", low):
        return "WRITTEN_AND_ORAL_EXAM"
    if re.search(r"(sözlü\s+sınav|mülakat|uygulamalı\s+sınav)", low):
        return "ORAL_EXAM"
    if re.search(r"(puan\s+sıralama|sözlü.{0,15}yapılmaksızın|kpss\s+puan\s+üstünlüğü|mülakatsız)", low):
        return "SCORE_RANKING"
    return "UNKNOWN"


def _parse_iso_dt(raw: str | None, end_of_day: bool = False) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s or s.upper() in ("UNKNOWN", "DATE_UNKNOWN", "NONE", "NULL"):
        return None
    try:
        if len(s) == 10 and re.match(r"^\d{4}-\d{2}-\d{2}$", s):
            dt = datetime.fromisoformat(s)
            if end_of_day:
                return dt.replace(hour=23, minute=59, second=59, tzinfo=ISTANBUL_TZ)
            return dt.replace(hour=0, minute=0, second=0, tzinfo=ISTANBUL_TZ)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ISTANBUL_TZ)
        return dt.astimezone(ISTANBUL_TZ)
    except ValueError:
        return None


def compute_campaign_state(
    app_start: str | None,
    app_end: str | None,
    now_iso: str | None = None,
    title: str = "",
    announcement_event: str = "ORIGINAL_RECRUITMENT",
    explicit_state: str | None = None,
) -> str:
    """
    Europe/Istanbul saat diliminde deterministik ve dinamik kampanya durumu hesaplar.
    - ASLA sabit APPLICATION_OPEN döndürmez; tarih varsa her zaman now_iso'ya göre hesaplar.
    - Yayın tarihinden başvuru tarihi ASLA türetilmez.
    - Tarihi eksik/bilinmeyen kayıtlar REVIEW_REQUIRED döndürür.
    """
    low_t = tr_lower(title or "")
    if _CANCELLED_RE.search(low_t) or explicit_state in ("CANCELLED", "APPLICATION_CANCELLED"):
        return "CANCELLED"
    if _SUSPENDED_RE.search(low_t) or explicit_state == "SUSPENDED":
        return "SUSPENDED"
    if announcement_event in ("LOTTERY_RESULT", "EXAMINATION_RESULT", "FINAL_PLACEMENT_RESULT"):
        return "APPLICATION_CLOSED"

    start_dt = _parse_iso_dt(app_start, end_of_day=False)
    end_dt = _parse_iso_dt(app_end, end_of_day=True)
    if start_dt is not None and end_dt is not None:
        now_dt = _parse_iso_dt(now_iso) or datetime.now(ISTANBUL_TZ)
        if now_dt > end_dt:
            return "APPLICATION_CLOSED"
        if now_dt < start_dt:
            return "UPCOMING"
        return "APPLICATION_OPEN"
    if end_dt is not None:
        now_dt = _parse_iso_dt(now_iso) or datetime.now(ISTANBUL_TZ)
        if now_dt > end_dt:
            return "APPLICATION_CLOSED"
    # Tarihler eksikse eski/sabit 'APPLICATION_OPEN' ASLA devralınmaz; REVIEW_REQUIRED döndürülür
    if explicit_state == "APPLICATION_CLOSED":
        return "APPLICATION_CLOSED"
    return "REVIEW_REQUIRED"


def classify_record(
    title: str,
    institution: str,
    source_id: str = "",
    body_snippet: str = "",
    occupation: str = "",
    legal_basis: str = "",
    app_start: str | None = None,
    app_end: str | None = None,
    now_iso: str | None = None,
    explicit_campaign_state: str | None = None,
) -> dict[str, Any]:
    inst_id, inst_name = normalize_institution(institution, source_id)
    event = classify_announcement_event(title, body_snippet)
    emp_type = classify_employment_type(inst_name, title, body_snippet, occupation, legal_basis)
    method = classify_recruitment_method(title, body_snippet)
    c_state = compute_campaign_state(
        app_start=app_start,
        app_end=app_end,
        now_iso=now_iso,
        title=title,
        announcement_event=event,
        explicit_state=explicit_campaign_state,
    )
    if event in EXCLUDED_NON_RECRUITMENT_EVENTS:
        c_state = "REVIEW_REQUIRED"

    legacy_type = EVENT_TO_LEGACY_TYPE.get(event, "UNKNOWN_REVIEW_REQUIRED")
    if event == "ORIGINAL_RECRUITMENT":
        if c_state == "APPLICATION_OPEN":
            legacy_type = "APPLICATION_OPEN"
        elif c_state == "UPCOMING":
            legacy_type = "APPLICATION_UPCOMING"
        elif c_state == "APPLICATION_CLOSED":
            legacy_type = "APPLICATION_CLOSED"

    is_active_opportunity = (
        event == "ORIGINAL_RECRUITMENT"
        and c_state == "APPLICATION_OPEN"
    )
    can_notify_new_opportunity = is_active_opportunity

    return {
        "institutionId": inst_id,
        "officialInstitution": inst_name,
        "employmentType": emp_type,
        "recruitmentMethod": method,
        "announcementEvent": event,
        "campaignState": c_state,
        "announcementType": legacy_type,
        "isActiveOpportunity": is_active_opportunity,
        "canNotifyNewOpportunity": can_notify_new_opportunity,
        "isFollowUpEvent": event in FOLLOW_UP_EVENTS,
        "isExcludedNonRecruitment": event in EXCLUDED_NON_RECRUITMENT_EVENTS,
    }
