"""Aşama 5.4.3: Evrensel, deterministik, kanıta dayalı kamu alımı sınıflandırma ve kalite kapısı modülü.

Ayrıştırılan bağımsız boyutlar:
- `institution`: Normalize edilmiş resmi kurum adı ve kanonik kimlik (`institution_id`).
- `occupation`: Pozisyon/meslek/unvan adı (sivil işçi, mühendis, polis vb.).
- `employment_type`: İstihdam türü (`CIVIL_SERVANT`, `CONTRACTED_PUBLIC_PERSONNEL`,
  `PUBLIC_PERMANENT_WORKER`, `PUBLIC_TEMPORARY_WORKER`, `MUNICIPAL_COMPANY_WORKER`,
  `POLICE_RECRUITMENT`, `MILITARY_RECRUITMENT`, `OTHER_SPECIALIZED_RECRUITMENT`, `UNKNOWN`).
- `recruitment_method`: Alım/seçme yöntemi (`CENTRAL_PLACEMENT`, `LOTTERY_BASED`,
  `ORAL_EXAM`, `WRITTEN_AND_ORAL_EXAM`, `SCORE_RANKING`, `INTERVIEW_AND_PHYSICAL`, `UNKNOWN`).
- `announcement_event`: Geriye uyumlu olay sınıfı (`ORIGINAL_RECRUITMENT`, `AMENDMENT`,
  `DEADLINE_EXTENSION`, `DOCUMENT_SUBMISSION`, `LOTTERY_ANNOUNCEMENT`, `LOTTERY_RESULT`,
  `EXAMINATION_ANNOUNCEMENT`, `EXAMINATION_RESULT`, `FINAL_PLACEMENT_RESULT`,
  `INTERNAL_PERSONNEL_TRANSFER`, `INTERNAL_APPOINTMENT`, `EXISTING_EMPLOYEE_NOTICE`,
  `UNRELATED_LEGISLATION`, `UNRELATED_NEWS`, `GENERAL_INFORMATION`, `UNKNOWN`).
- `universalCategory`: Aşama 5.4.3'ün 19 ayrıştırılmış kategorisi.
- `campaign_state`: Kampanya yaşam döngüsü (`UPCOMING`, `APPLICATION_OPEN`,
  `APPLICATION_CLOSED`, `SUSPENDED`, `CANCELLED`, `REVIEW_REQUIRED`).
- `triageDisposition`: 4 inceleme/karantina kovası + doğrulanmış yaşam döngüsü durumları.

Kesin kurallar:
- Hiçbir kural sabit duyuru ID'sine bağımlı değildir; tüm kurallar genelleştirilebilir ve deterministiktir.
- EGM, MSB, Jandarma, Sahil Güvenlik gibi kurumların SİVİL alımları ASLA polis/asker sayılmaz.
- Sosyal güvenlik/vergi/prim/mevzuat süre uzatımları ASLA alım başvuru süresi uzatımı sayılmaz.
- Kurum içi yer değiştirme, yeniden atama kurası ve mevcut personel tebligatları dış alım değildir.
- Yayın tarihinden başvuru tarihi TÜRETİLMEZ.
- KPSS bilgisi eksikse ASLA KPSS'siz varsayılmaz.
- Bilinmeyen bitiş saatleri doğrulanmış kesin saat olarak işaretlenmez.
- Kura, sınav, mülakat, evrak teslim, sonuç, düzeltme, süre uzatımı ve haberler yeni açık fırsat oluşturmaz.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

ISTANBUL_TZ = timezone(timedelta(hours=3))
CLASSIFICATION_RULES_VERSION = "5.4.3-v1"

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
    "INTERNAL_PERSONNEL_TRANSFER",
    "INTERNAL_APPOINTMENT",
    "EXISTING_EMPLOYEE_NOTICE",
    "UNRELATED_LEGISLATION",
    "UNRELATED_NEWS",
    "GENERAL_INFORMATION",
    "UNKNOWN",
)

# Stage 5.4.3 — 19 canonical universal classification categories
UNIVERSAL_CATEGORIES = (
    "NEW_PUBLIC_RECRUITMENT",
    "UPCOMING_RECRUITMENT",
    "OPEN_APPLICATION",
    "CLOSED_APPLICATION",
    "APPLICATION_DEADLINE_EXTENSION",
    "RECRUITMENT_AMENDMENT",
    "RECRUITMENT_CANCELLATION",
    "DOCUMENT_SUBMISSION",
    "LOTTERY_ANNOUNCEMENT",
    "EXAMINATION_ANNOUNCEMENT",
    "INTERVIEW_ANNOUNCEMENT",
    "RECRUITMENT_RESULT",
    "INTERNAL_PERSONNEL_TRANSFER",
    "INTERNAL_APPOINTMENT",
    "EXISTING_EMPLOYEE_NOTICE",
    "GENERAL_INSTITUTIONAL_INFO",
    "UNRELATED_INSTITUTIONAL_NEWS",
    "UNRELATED_LEGISLATION",
    "UNRESOLVED_ANNOUNCEMENT",
)

TRIAGE_DISPOSITIONS = (
    "VERIFIED_ACTIVE_OPPORTUNITY",
    "VERIFIED_UPCOMING_RECRUITMENT",
    "VERIFIED_CLOSED_ARCHIVE",
    "LINKED_FOLLOW_UP",
    "REVIEW_POTENTIAL_RECRUITMENT",
    "REVIEW_UNLINKED_FOLLOW_UP",
    "REVIEW_EVENT_IDENTITY_CONFLICT",
    "QUARANTINE_GENERAL_INFO",
    "QUARANTINE_IRRELEVANT",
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
    "INTERNAL_PERSONNEL_TRANSFER",
    "INTERNAL_APPOINTMENT",
    "EXISTING_EMPLOYEE_NOTICE",
    "UNRELATED_LEGISLATION",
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
    "INTERNAL_PERSONNEL_TRANSFER": "INTERNAL_PERSONNEL_TRANSFER",
    "INTERNAL_APPOINTMENT": "INTERNAL_APPOINTMENT",
    "EXISTING_EMPLOYEE_NOTICE": "EXISTING_EMPLOYEE_NOTICE",
    "UNRELATED_LEGISLATION": "UNRELATED_LEGISLATION",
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
    "INTERNAL_PERSONNEL_TRANSFER": "GENERAL_INFORMATION",
    "INTERNAL_APPOINTMENT": "GENERAL_INFORMATION",
    "EXISTING_EMPLOYEE_NOTICE": "GENERAL_INFORMATION",
    "UNRELATED_LEGISLATION": "UNRELATED_NEWS",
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


# --- Generic Deterministic Classification Patterns (NO hardcoded announcement IDs!) ---
_UNRELATED_NEWS_RE = re.compile(
    r"(başsağlığı|bassagligi|taziye|cenaze|vefat|son\s+yolculuğuna|defnedildi|"
    r"rahmet\s+diliyoruz|allah'tan\s+rahmet|merhum\b|merhume\b|"
    r"ziyaret\s+etti|çalıştay|sempozyum|konferans|toplantı\s+yapıldı|"
    r"kutlama\s+mesaj|bayram\s+mesaj|doğrudan\s+temin|mal\s+alım|yapım\s+işi|"
    r"ihale\s+ilan|ihale\s+sonuç|satın\s+alma|araç\s+kiralama|ekipman\s+alım|"
    r"operasyon\w*\s+sonuç|ele\s+geçirildi|gözaltına\s+alındı)",
    re.I,
)

# Sosyal güvenlik, prim, vergi, yapılandırma ve genel mevzuat değişiklikleri
_UNRELATED_LEGISLATION_RE = re.compile(
    r"(prim\s+ödeme|bildirge\s+verme|sigorta\s+prim|prim\s+teşvik|prim\s+borc|"
    r"borç\s+yapılandırma|yapılandırma\s+başvuru|yapılandırma\s+süres|"
    r"7440\s+sayılı|5510\s+sayılı|sosyal\s+sigortalar|genel\s+sağlık\s+sigortası|"
    r"\bgss\b\s+(?:prim|borç|gelir\s+testi|ödeme)|işsizlik\s+ödeneği|kısa\s+çalışma\s+ödeneği|"
    r"vergi\s+(?:beyanname|ödeme|yapılandırma|muafiyet)|beyanname\s+verme|"
    r"sgk\s+(?:genelge|tebliğ|duyuru\s+prim)|idari\s+para\s+cezası|"
    r"mevzuat\s+değişikliği|yönetmelik\s+değişikliği|kanun\s+teklifi|"
    r"kanun\s+hükmünde\s+kararname\s+değişikli|tebliğde\s+değişiklik|"
    r"asgari\s+ücret\s+desteği|emekli\s+(?:aylık|ikramiye|promosyon))",
    re.I,
)

# DHY (Devlet Hizmeti Yükümlülüğü) mevcut yerleştirme/idari bildirim ve tebligatları (dönem numarasından bağımsız!)
_DHY_BASE_RE = re.compile(
    r"(devlet\s+hizmeti?\s+yükümlülüğ\w*|\bdhy(?:'[a-zçğıöşü]+|\b))",
    re.I,
)
_DHY_ADMIN_NOTICE_CUE_RE = re.compile(
    r"(tebligat\w*|bildirim\w*|göreve\s+başlama|atama\s+iptal\w*|erteleme|muafiyet|"
    r"isim\s+liste\w*|yerleştirme\s+sonuç\w*|atama\s+sonuç\w*|bilgilendirme|"
    r"işlem\w*\s+hakkında|kayıt\s+işlem\w*|evrak\s+teslim|belge\s+teslim|"
    r"mazeret\s+sonuç\w*|duyuru(?:su)?\b|hakkında\b)",
    re.I,
)

# Kurum içi yer değiştirme / tayin / mazeret / DHY / yeniden atama kuraları (dış alım DEĞİLDİR!)
_INTERNAL_TRANSFER_RE = re.compile(
    r"(iller\s+arası\s+yer\s+değiş|kurum\s+içi\s+yer\s+değiş|kurumlar\s+arası\s+yer\s+değiş|"
    r"isteğe\s+bağlı\s+yer\s+değiş|yer\s+değiştirme\s+(?:kura|kur'a|suretiyle|duyuru|takvim|başvuru|sonuç)|"
    r"yer\s+değişikliği\s+(?:kura|kur'a|duyuru|takvim|başvuru|sonuç)|"
    r"il\s+içi\s+(?:atama|yer\s+değiş|tayin)|il\s+dışı\s+(?:atama|yer\s+değiş|tayin)|"
    r"eş\s+durumu\s+(?:kura|kur'a|atama|yer\s+değiş|mazeret)|"
    r"sağlık\s+mazereti|öğrenim\s+durumu\s+(?:mazeret|atama|tayin)|"
    r"mazeret\s+(?:atama|kura|kur'a|durumu|tayin)|dönem\s+tayin\w*|tayin\s+duyuru\w*|"
    r"naklen\s+atama|kurum\s+içi\s+atama|kurumlar\s+arası\s+(?:naklen|atama|geçiş|kura|kur'a)|"
    r"yeniden\s+atama\s+(?:kura|kur'a)\w*|açıktan\s+ve\s+naklen\s+atama\s+(?:kura|kur'a)|"
    r"devlet\s+hizmeti?\s+yükümlülüğ\w*|\bdhy(?:'[a-zçğıöşü]+|\b)\s*(?:kura|kur'a|atama|duyuru|münhal|sonuç|ilan|liste|takvim|ek|başvuru|yerleştirme)|"
    r"\d{2,3}\.\s*dönem\s+(?:devlet\s+hizmeti?\s+yükümlülüğ\w*|\bdhy\b)|"
    r"görevde\s+yükselme|unvan\s+değişikliği|becayiş|alt\s+bölge\s+tayin|"
    r"hizmet\s+bölgesi\s+tayin|standart\s+kadro\s+yer\s+değiş|kurum\s+içi\s+kura|"
    r"sözleşmeli\s+personel\s+kuraları)",
    re.I,
)

# Mevcut personelin kadroya geçirilmesi / kurum içi veya özel statülü yeniden atanması
_INTERNAL_APPOINTMENT_RE = re.compile(
    r"(kadroya\s+geçiş|kadroya\s+geçirilme\w*|sözleşmeli\s+personelin\s+kadroya|"
    r"663\s+sayılı\s+khk\s*(?:45/a|kapsamında\s+kadro)|45/a\s+kapsamında\s+sözleşmeli|"
    r"mevcut\s+personelin\s+atanma\w*|asaleten\s+atanma|aday\s+memurluğun\s+kalk|"
    r"atama\s+işlemleri\s+tamamlanan\s+mevcut|iç\s+atama\s+duyurusu)",
    re.I,
)

# Halihazırda çalışan personele yönelik idari duyuru ve tebligatlar
_EXISTING_EMPLOYEE_NOTICE_RE = re.compile(
    r"(görevden\s+ayrılma|göreve\s+başlama\s+tebligat|atama\s+tebligat\w*|personel\s+tebligat\w*|"
    r"atama\s+iptal\w*|görevlendirme\s+duyuru\w*|geçici\s+görevlendirme|vekalet\s+görev|"
    r"istifa\s+eden\s+personel|müstafi\s+sayıl|emeklilik\s+işlem|disiplin\s+(?:soruşturma|ceza|kurul)|"
    r"nöbet\s+çizelge|nöbet\s+ücret|döner\s+sermaye|ek\s+ödeme|mesai\s+düzenleme|"
    r"hizmet\s+içi\s+eğitim|intibak\s+işlem|kademe\s+ilerleme|terfi\s+işlem|izin\s+yönerge|"
    r"personel\s+bilgilendirme\s+tebligat|sağlık\s+personeli\s+atama\s+tebligat|"
    r"4/b\s+sözleşmeli\s+personel\s+tebligat|sözleşme\s+yenileme\s+duyuru)",
    re.I,
)

# Açık dış kamu alımı / yeni istihdam sinyali (iç transfer ve tebligat istisnası için sıkı kontrol)
_EXPLICIT_EXTERNAL_RECRUITMENT_CUE_RE = re.compile(
    r"(\b\d+\s*(?:sürekli|daimi|geçici)\s+işçi\b|"
    r"açıktan\s+atama\s+ilan|ilk\s+defa\s+atama|kpss-\d{4}/[12]|"
    r"merkezi\s+yerleştirme|tercih\s+kılavuzu|"
    r"\b\d+\s*(?:sözleşmeli|kadrolu)\s+(?:personel|mühendis|memur|bilişim|sağlık|büro|destek)\s+alım|"
    r"işkur\s+aracılığıyla.{0,30}işçi\s+alım)",
    re.I,
)

_RECRUITMENT_CAMPAIGN_REF_RE = re.compile(
    r"(alım[ıi]?\b|temin[ıi]?\b|personel\s+alım|işçi\s+alım|memur\s+alım|"
    r"kpss[- ]?\d{4}/[12]|tercih\s+işlem|tercih\s+süre|yerleştirme\s+tercih|"
    r"sözleşmeli\s+(?:personel|mühendis|bilişim)|kadro\s+ve\s+pozisyon|"
    r"pomem|pmyo|paem|bekçi\s+alım|subay|astsubay|uzman\s+erbaş|uzman\s+yardımcı|"
    r"infaz\s+ve\s+koruma|sınav\s+başvuru|öğretim\s+(?:üyesi|elemanı))",
    re.I,
)

_CANCELLED_RE = re.compile(
    r"(ilanın\s+iptal|alımın\s+iptal|sınavın\s+iptal|yerleştirmenin\s+iptal|"
    r"başvuruların\s+iptal|iptaline\s+ilişkin|\biptal\s+edilmiştir\b|\biptal\s+duyurusu\b)",
    re.I,
)
_SUSPENDED_RE = re.compile(
    r"(askıya\s+alın|ertelendi|ertelenmesine|durduruldu|yürütmesi\s+durdurul)",
    re.I,
)
_DEADLINE_EXT_RE = re.compile(
    r"(süre(?:si|nin|lerin)?\s+uzat|süre\s+uzatım|tercih\s+süre.{0,25}uzat|"
    r"başvuru\s+süre.{0,25}uzat|tercih\s+işlem\w*.{0,20}uzat|ek\s+süre\s+veril|tarihine\s+kadar\s+uzat)",
    re.I,
)
_AMENDMENT_RE = re.compile(
    r"(düzeltme\s+(?:ilan|duyuru)|zeyilname|revize\s+(?:ilan|duyuru|kılavuz)|"
    r"değişiklik\s+duyurusu|hata\s+düzeltme|ilan\s+metninde\s+değişiklik)",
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
    r"kura\s+tarih|kura\s+yeri|kura\s+takvim|kura\s+liste|kurası\s+hakkında)",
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
_INTERVIEW_ANN_RE = re.compile(
    r"(mülakat\s+(?:tarih|duyuru|takvim|yeri|çağrı)|mülakata\s+girmeye\s+hak\s+kazanan|"
    r"sözlü\s*(?:/\s*uygulamalı\s*)?sınav\s*(?:tarih|duyuru|takvim|yeri)|"
    r"sözlü\s*(?:/\s*uygulamalı\s*)?sınava\s+girmeye\s+hak\s+kazanan)",
    re.I,
)
_EXAM_ANN_RE = re.compile(
    r"(uygulamalı\s+sınava\s+girmeye\s+hak\s+kazanan|"
    r"sınava\s+girmeye\s+hak\s+kazanan|"
    r"sınav\s+(?:tarih|takvim|giriş\s+belge|yeri)|uygulamalı\s+sınav\s+(?:tarih|duyuru)|"
    r"yazılı\s+sınav\s+(?:tarih|duyuru|takvim|yeri))",
    re.I,
)
_GENERIC_INFO_PAGE_RE = re.compile(
    r"(^(?:(?:sahil\s+güvenlik\s+komutanlığı|jandarma\s+genel\s+komutanlığı|millî?\s+savunma\s+bakanlığı)\s+)?"
    r"(?:sözleşmeli\s+personel|uzman\s+erbaş|sözleşmeli\s+er|astsubay|subay|personel)"
    r"(?:\s+(?:temini|temin|alımı|alım)(?:\s+(?:hakkında|bilgileri|rehberi|şartları|koşulları|esasları|sayfası|faaliyetleri))?)?$|"
    r"^(?:personel\s+temini|personel\s+temin|personel\s+başkanlığı|duyurular|ilanlar|"
    r"sınavlar|başvuru\s+bilgileri|genel\s+bilgiler|sıkça\s+sorulan\s+sorular|sss|"
    r"kurumdışı\s+kamu\s+işçi\s+alım\s+ilanları|kamu\s+memur\s+alım\s+ilanları|"
    r"sahil\s+güvenlik\s+komutanlığı\s+personel\s+temini|personel\s+temin\s+faaliyetleri|"
    r"temin\s+ve\s+alım\s+işlemleri|kariyer\s+ve\s+personel|insan\s+kaynakları|"
    r"sürekli\s+işçi\s+alımı\s+hakkında\s+genel\s+bilgi|"
    r"sözleşmeli\s+personel\s+hakkında\s+bilgilendirme|"
    r"bilgilendirme\s+sayfası|başvuru\s+rehberi|nasıl\s+başvuru\s+yapılır|"
    r"temin\s+şartları|genel\s+başvuru\s+koşulları|aday\s+bilgilendirme)$|"
    r"sıkça\s+sorulan\s+sorular|\bsss\b|genel\s+bilgilendirme|hakkında\s+genel\s+bilgi|tanıtım\s+broşür|"
    r"mevzuat\s+ve\s+yönetmelik|hizmet\s+standartları|iletişim\s+bilgileri|"
    r"temin\s+şartları\s+ve\s+koşulları|genel\s+başvuru\s+şartları|genel\s+başvuru\s+koşulları|"
    r"boy[- ]kilo\s+tablosu|ön\s+sağlık\s+muayenesi\s+bilgileri|aday\s+bilgilendirme\s+sayfası|"
    r"temin\s+faaliyetleri\s+hakkında|personel\s+temini\s+genel\s+esaslar)",
    re.I,
)
_EXPLICIT_GUIDE_CUE_RE = re.compile(
    r"(şartları|koşulları|genel\s+bilgi|bilgilendirme|rehber|boy[- ]kilo|\bsss\b|"
    r"sıkça\s+sorulan|nasıl\s+başvuru|genel\s+esaslar|tanıtım\s+broşür)",
    re.I,
)
_SPECIFIC_CAMPAIGN_SIGNAL_RE = re.compile(
    r"(kpss-\d{4}/[12]|\b\d{1,5}\s+(?:sürekli|daimi|geçici|sözleşmeli|memur|mühendis|personel|bilişim|bekçi|uzman|subay|astsubay)\b|"
    r"\(\s*\d{1,5}\s+(?:pozisyon|kadro|kişi)\s*\)|"
    r"\b20\d{2}\s*(?:yılı\b.{0,50}(?:alım|ilan|temin|başvuru|sınav)|/\d\b|\s*dönem\b.{0,40}(?:alım|ilan|temin|başvuru)))",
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
_PORTAL_INFO_URL_RE = re.compile(
    r"/(?:personel-temini|personel-temin|duyurular|ilanlar|kurumdisi-kamu-isci-alim-ilanlari|"
    r"temin-sartlari|genel-bilgiler|sss|aday-bilgilendirme|"
    r"(?:personel|subay|astsubay|uzman-erbas|sozlesmeli-er|sozlesmeli-personel|memur|isci)"
    r"-(?:temini|temin|alimi|alim)(?:-sartlari|-bilgileri|-rehberi)?)/?$",
    re.I,
)


def _has_explicit_time(raw: str | None) -> bool:
    return bool(raw and re.search(r"T\d{2}:\d{2}", str(raw)))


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


def _is_valid_iso_timestamp(raw: str | None) -> bool:
    return bool(raw and _has_explicit_time(raw) and _parse_iso_dt(raw) is not None)


def _is_generic_info_page(title_low: str, url_low: str, app_start: str | None, app_end: str | None, quota: int | None) -> bool:
    has_dates_or_quota = bool((app_start and app_end) or (quota is not None and quota > 0))
    if has_dates_or_quota:
        return False
    # Açık rehber/şartlar/bilgilendirme sayfası ibaresi varsa yıl içerse bile statik referans sayfasıdır
    if _EXPLICIT_GUIDE_CUE_RE.search(title_low) and not re.search(r"(kpss-\d{4}/[12]|\b\d{1,5}\s+(?:sürekli|daimi|geçici|sözleşmeli|memur|mühendis|personel|subay|astsubay|uzman)\b)", title_low):
        return True
    if _SPECIFIC_CAMPAIGN_SIGNAL_RE.search(title_low):
        return False
    if _GENERIC_INFO_PAGE_RE.search(title_low.rstrip(" .…:")):
        return True
    if _PORTAL_INFO_URL_RE.search(url_low.split("?", 1)[0]):
        if not re.search(r"(20\d{2}|alım[ıi]\s+ilan|ilan[ıi]\b)", title_low):
            return True
    return False


def classify_announcement_event(
    title: str,
    body_snippet: str = "",
    *,
    url: str = "",
    official_documents: list[str] | None = None,
    application_instructions: str = "",
    eligibility_requirements: str = "",
    app_start: str | None = None,
    app_end: str | None = None,
    quota: int | None = None,
    recruitment_references: list[str] | None = None,
    parent_announcement_id: str | None = None,
    deadline_changed: bool | None = None,
) -> str:
    """Deterministik, kanıta dayalı duyuru olayı sınıflandırması (geriye uyumlu event kodları)."""
    low_t = tr_lower(title or "").strip()
    low_b = tr_lower((body_snippet or "")[:1200])
    low_u = tr_lower(url or "").strip()
    combined_doc = tr_lower(" ".join(official_documents or []))
    combined_refs = tr_lower(" ".join(recruitment_references or []))
    combined_meta = " ".join(part for part in (low_t, low_b[:400], combined_doc[:200], combined_refs[:200]) if part)
    full_evidence = f"{low_t} {low_b}"

    if not low_t:
        return "UNKNOWN"

    # 1. Kesinlikle ilgisiz haber / taziye / ihale
    if _UNRELATED_NEWS_RE.search(low_t):
        return "UNRELATED_NEWS"

    # 2. Sosyal güvenlik / prim / vergi / yapılandırma / genel mevzuat değişikliği
    #    (NOT: açık dış kamu alımı kampanyası yoksa süre uzatımı olsa bile ASLA DEADLINE_EXTENSION olamaz!)
    has_external_rec = bool(_EXPLICIT_EXTERNAL_RECRUITMENT_CUE_RE.search(low_t))
    if _UNRELATED_LEGISLATION_RE.search(full_evidence) and not has_external_rec:
        return "UNRELATED_LEGISLATION"

    # 3. DHY idari bildirim/tebligat ve kurum içi yer değiştirme / tayin / mazeret / yeniden atama kuraları
    if _DHY_BASE_RE.search(low_t) and _DHY_ADMIN_NOTICE_CUE_RE.search(low_t) and not re.search(r"(kura|kur'a|münhal)", low_t) and not has_external_rec:
        return "EXISTING_EMPLOYEE_NOTICE"
    if _INTERNAL_TRANSFER_RE.search(low_t) and not has_external_rec:
        return "INTERNAL_PERSONNEL_TRANSFER"
    if _DHY_BASE_RE.search(low_t) and not has_external_rec:
        return "EXISTING_EMPLOYEE_NOTICE"
    if _INTERNAL_TRANSFER_RE.search(low_b) and "kura" in low_t and not has_external_rec:
        return "INTERNAL_PERSONNEL_TRANSFER"

    # 4. Mevcut personelin kadroya geçişi / kurum içi atama
    if _INTERNAL_APPOINTMENT_RE.search(low_t) and not has_external_rec:
        return "INTERNAL_APPOINTMENT"

    # 5. Mevcut personele yönelik idari duyuru / tebligat
    if _EXISTING_EMPLOYEE_NOTICE_RE.search(low_t) and not has_external_rec:
        return "EXISTING_EMPLOYEE_NOTICE"

    # 6. İptal ve düzeltme duyuruları
    if _CANCELLED_RE.search(low_t) or _AMENDMENT_RE.search(low_t):
        return "AMENDMENT"

    # 7. Süre uzatımı: MUTLAKA tanımlanabilir alım/tercih kampanyası sinyali içermeli!
    if _DEADLINE_EXT_RE.search(low_t):
        has_rec_signal = bool(
            _RECRUITMENT_CAMPAIGN_REF_RE.search(combined_meta)
            or parent_announcement_id
            or deadline_changed is True
            or (application_instructions and "başvuru" in tr_lower(application_instructions))
        )
        if has_rec_signal and not _UNRELATED_LEGISLATION_RE.search(low_t):
            return "DEADLINE_EXTENSION"
        if _UNRELATED_LEGISLATION_RE.search(full_evidence):
            return "UNRELATED_LEGISLATION"
        return "UNKNOWN"

    # 8. Evrak teslim / kura / sonuç / mülakat / sınav takip duyuruları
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
    if _INTERVIEW_ANN_RE.search(low_t) or _EXAM_ANN_RE.search(low_t):
        return "EXAMINATION_ANNOUNCEMENT"

    # 9. Genel kurumsal / portal bilgilendirme sayfaları (örn. Sahil Güvenlik genel şartlar sayfası)
    if _is_generic_info_page(low_t, low_u, app_start, app_end, quota):
        return "GENERAL_INFORMATION"

    # 10. Orijinal dış kamu alımı
    if _ORIGINAL_RECRUITMENT_RE.search(low_t):
        return "ORIGINAL_RECRUITMENT"

    # 11. Gövde üzerinden taziye/vefat yakalama
    if any(k in low_b for k in ("başsağlığı dileriz", "cenaze namazı", "vefat etmiştir", "son yolculuğuna uğurlandı")):
        return "UNRELATED_NEWS"
    # 12. Gövde üzerinden kurum içi transfer yakalama
    if _INTERNAL_TRANSFER_RE.search(low_b) and not has_external_rec:
        return "INTERNAL_PERSONNEL_TRANSFER"
    # 13. Gövde üzerinden mevcut personel tebligatı yakalama
    if _EXISTING_EMPLOYEE_NOTICE_RE.search(low_b) and not has_external_rec:
        return "EXISTING_EMPLOYEE_NOTICE"
    # 14. Başvuru talimatı + tarih + kota güçlü dış alım kanıtı
    if (app_start and app_end) and quota and quota > 0 and (application_instructions or eligibility_requirements):
        return "ORIGINAL_RECRUITMENT"

    return "UNKNOWN"


def map_universal_category(
    title: str,
    event: str,
    campaign_state: str,
    body_snippet: str = "",
) -> str:
    """19 Aşama 5.4.3 evrensel kategorisinden tam olarak birini döndürür."""
    low_t = tr_lower(title or "").strip()
    if event == "INTERNAL_PERSONNEL_TRANSFER":
        return "INTERNAL_PERSONNEL_TRANSFER"
    if event == "INTERNAL_APPOINTMENT":
        return "INTERNAL_APPOINTMENT"
    if event == "EXISTING_EMPLOYEE_NOTICE":
        return "EXISTING_EMPLOYEE_NOTICE"
    if event == "UNRELATED_LEGISLATION":
        return "UNRELATED_LEGISLATION"
    if event == "UNRELATED_NEWS":
        return "UNRELATED_INSTITUTIONAL_NEWS"
    if event == "GENERAL_INFORMATION":
        return "GENERAL_INSTITUTIONAL_INFO"
    if event == "DEADLINE_EXTENSION":
        return "APPLICATION_DEADLINE_EXTENSION"
    if event == "AMENDMENT":
        if _CANCELLED_RE.search(low_t) or campaign_state == "CANCELLED":
            return "RECRUITMENT_CANCELLATION"
        return "RECRUITMENT_AMENDMENT"
    if event == "DOCUMENT_SUBMISSION":
        return "DOCUMENT_SUBMISSION"
    if event == "LOTTERY_ANNOUNCEMENT":
        return "LOTTERY_ANNOUNCEMENT"
    if event == "EXAMINATION_ANNOUNCEMENT":
        if _INTERVIEW_ANN_RE.search(low_t):
            return "INTERVIEW_ANNOUNCEMENT"
        return "EXAMINATION_ANNOUNCEMENT"
    if event in ("LOTTERY_RESULT", "EXAMINATION_RESULT", "FINAL_PLACEMENT_RESULT"):
        return "RECRUITMENT_RESULT"
    if event == "ORIGINAL_RECRUITMENT":
        if campaign_state == "CANCELLED":
            return "RECRUITMENT_CANCELLATION"
        if campaign_state == "APPLICATION_OPEN":
            return "OPEN_APPLICATION"
        if campaign_state == "UPCOMING":
            return "UPCOMING_RECRUITMENT"
        if campaign_state == "APPLICATION_CLOSED":
            return "CLOSED_APPLICATION"
        return "NEW_PUBLIC_RECRUITMENT"
    return "UNRESOLVED_ANNOUNCEMENT"


def classify_unresolved_bucket(title: str, url: str = "", event: str = "", emp_type: str = "") -> tuple[str, str]:
    """
    Çözümlenmemiş (REVIEW_REQUIRED) duyuruyu şeffaf bir alt kategoriye ve Türkçe gerekçeye ayırır.
    """
    low_t = tr_lower(title or "").strip()
    low_u = tr_lower(url or "").strip()
    if event == "INTERNAL_PERSONNEL_TRANSFER":
        return "INTERNAL_PERSONNEL_TRANSFER", "Kurum içi yer değiştirme, tayin, mazeret veya yeniden atama kurası; dış kamu alımı değildir."
    if event == "INTERNAL_APPOINTMENT":
        return "INTERNAL_APPOINTMENT", "Mevcut personelin kadroya geçişi veya kurum içi atama duyurusu; dış kamu alımı değildir."
    if event == "EXISTING_EMPLOYEE_NOTICE":
        return "EXISTING_EMPLOYEE_NOTICE", "Mevcut personele yönelik idari duyuru veya tebligat; dış kamu alımı değildir."
    if event == "UNRELATED_LEGISLATION":
        return "UNRELATED_LEGISLATION", "Sosyal güvenlik, prim, vergi veya genel mevzuat değişikliği; alım süresi uzatımı veya ilan değildir."
    if event == "EXAMINATION_ANNOUNCEMENT":
        return "EXAMINATION_OR_INTERVIEW_ANNOUNCEMENT", "Sınav/sözlü sınav/mülakat çağrısı veya takvimi; yeni alım kampanyası değildir, başvuru tarihleri ayrıca doğrulanmadı."
    if event == "EXAMINATION_RESULT":
        return "RECRUITMENT_RESULT", "Sınav/başvuru değerlendirme sonucu; yeni kontenjan oluşturmaz."
    if event in ("LOTTERY_ANNOUNCEMENT", "LOTTERY_RESULT"):
        return "LOTTERY_FOLLOW_UP", "Noter kurası takip duyurusu/sonucu; yeni kontenjan oluşturmaz."
    if event == "FINAL_PLACEMENT_RESULT":
        return "RECRUITMENT_RESULT", "Nihai yerleştirme sonucu; yeni kontenjan oluşturmaz."
    if event == "DEADLINE_EXTENSION":
        return "UNLINKED_DEADLINE_EXTENSION", "Doğrulanmış ana alım kampanyasına henüz bağlanmamış süre uzatımı duyurusu."
    if event == "GENERAL_INFORMATION" or _GENERIC_INFO_PAGE_RE.search(low_t.rstrip(" .…:")):
        return "GENERAL_INFO_OR_PORTAL_PAGE", "Genel kurumsal bilgilendirme veya kalıcı personel temin portalı sayfası; tekil alım kampanyası değildir."
    if _PORTAL_INFO_URL_RE.search(low_u.split("?", 1)[0]) or "acikisilanara" in low_u or "sürekli açık" in low_t:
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

    if re.search(r"(pomem|pmyo|paem|polis\s+memuru|çarşı\s+ve\s+mahalle\s+bekçi|komiser\s+yardımcı|bekçi\s+alım)", low):
        return "POLICE_RECRUITMENT"
    if re.search(r"(subay\s+temin|astsubay\s+temin|uzman\s+erbaş|sözleşmeli\s+er\b|msü\b|milli\s+savunma\s+üniversite|jandarma\s+uzman|sahil\s+güvenlik\s+uzman|askeri\s+öğrenci)", low):
        return "MILITARY_RECRUITMENT"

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


def compute_campaign_state(
    app_start: str | None,
    app_end: str | None,
    now_iso: str | None = None,
    title: str = "",
    announcement_event: str = "ORIGINAL_RECRUITMENT",
    explicit_state: str | None = None,
) -> str:
    """Europe/Istanbul saat diliminde deterministik ve dinamik kampanya durumu hesaplar."""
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
    if explicit_state == "APPLICATION_CLOSED":
        return "APPLICATION_CLOSED"
    return "REVIEW_REQUIRED"


def classify_triage_disposition(
    ann: dict[str, Any],
    now_iso: str | None = None,
) -> tuple[str, str]:
    """
    Her duyuruyu 4 inceleme/karantina kovasından veya doğrulanmış yaşam döngüsü durumlarından
    tam olarak birine ayırır; Türkçe gerekçesini döndürür.
    """
    ev = str(ann.get("announcementEvent") or "UNKNOWN")
    cs = str(ann.get("campaignState") or "REVIEW_REQUIRED")
    parent_id = ann.get("parentAnnouncementId") or ann.get("linkedRecruitmentId")
    ver_status = str(ann.get("verificationStatus") or "").upper()

    if ev == "GENERAL_INFORMATION":
        return (
            "QUARANTINE_GENERAL_INFO",
            "Genel kurumsal bilgilendirme, şartlar veya portal rehber sayfası; tekil alım kampanyası değildir.",
        )
    if ev in (
        "INTERNAL_PERSONNEL_TRANSFER",
        "INTERNAL_APPOINTMENT",
        "EXISTING_EMPLOYEE_NOTICE",
        "UNRELATED_LEGISLATION",
        "UNRELATED_NEWS",
    ):
        _, reason = classify_unresolved_bucket(
            str(ann.get("title") or ""),
            str(ann.get("officialAnnouncementUrl") or ann.get("officialUrl") or ""),
            ev,
            str(ann.get("employmentType") or ""),
        )
        return "QUARANTINE_IRRELEVANT", reason

    if ann.get("eventIdentityStatus") == "IDENTITY_CONFLICT_REVIEW_REQUIRED":
        return (
            "REVIEW_EVENT_IDENTITY_CONFLICT",
            str(
                ann.get("identityConflictReason")
                or "Aynı kurum ve başlığa sahip farklı resmî URL'ler; olay kimliği (sınav tarihi/belge no/kampanya) doğrulanamadığı için birleştirilmedi ve incelemeye alındı."
            ),
        )

    if ev in FOLLOW_UP_EVENTS:
        if parent_id:
            return (
                "LINKED_FOLLOW_UP",
                f"Doğrulanmış ana alım kampanyasına ({parent_id}) bağlı takip duyurusu; yeni kontenjan oluşturmaz.",
            )
        _, reason = classify_unresolved_bucket(
            str(ann.get("title") or ""),
            str(ann.get("officialAnnouncementUrl") or ann.get("officialUrl") or ""),
            ev,
            str(ann.get("employmentType") or ""),
        )
        return "REVIEW_UNLINKED_FOLLOW_UP", reason

    if ev == "ORIGINAL_RECRUITMENT":
        if cs == "APPLICATION_CLOSED" or cs == "CANCELLED":
            return "VERIFIED_CLOSED_ARCHIVE", "Başvuru süresi tamamlanmış veya iptal edilmiş arşiv kampanyası."
        if cs == "UPCOMING" and ver_status != "REVIEW_REQUIRED":
            return "VERIFIED_UPCOMING_RECRUITMENT", "Doğrulanmış ileri tarihli kamu alım kampanyası."
        if cs == "APPLICATION_OPEN" and ver_status != "REVIEW_REQUIRED":
            gate = evaluate_active_opportunity_gate(ann, now_iso=now_iso)
            if gate["passed"]:
                return "VERIFIED_ACTIVE_OPPORTUNITY", "7 aşamalı aktif fırsat kalite kapısından geçti."
            return (
                "REVIEW_POTENTIAL_RECRUITMENT",
                "Aktif fırsat kalite kapısı eksik: " + ", ".join(gate["failedChecks"]),
            )
        return (
            "REVIEW_POTENTIAL_RECRUITMENT",
            "Olası gerçek dış alım duyurusu ancak resmi başvuru tarihleri, talimatlar veya kanıt doğrulaması eksik.",
        )

    return (
        "REVIEW_POTENTIAL_RECRUITMENT",
        "Belirleyici kanıt yetersiz; gerçek alım olma ihtimaline karşı silinmeden manuel inceleme kuyruğuna alındı.",
    )


def evaluate_active_opportunity_gate(
    ann: dict[str, Any],
    now_iso: str | None = None,
) -> dict[str, Any]:
    """
    Aşama 5.4.3 — 7 Zorunlu Aktif Fırsat Kalite Kapısı Kontrolü:
    1. HTTPS resmî URL
    2. Kampanya kimliği (`id`, `campaignId`, `institutionId`)
    3. Doğrulanmış başvuru tarihleri + Europe/Istanbul dinamik `APPLICATION_OPEN` + dürüst `deadlineTimeVerified`
    4. Gerçek ve tutarlı ISO-8601 doğrulama zaman damgası (`lastVerifiedIso` == `officialEvidence.verificationTimestampIso`)
    5. Başvuru talimatları / kanalı (`applicationChannel` / `applicationInstructions` / `officialApplicationUrl`)
    6. Doğrulanmış alım sınıflandırması (REVIEW_REQUIRED değil, çıkarılmış sahte KPSS'siz yok)
    7. Kota kanıtı varsa geçerli pozitif tam sayı
    """
    ev_obj = ann.get("officialEvidence") if isinstance(ann.get("officialEvidence"), dict) else {}
    url_val = str(
        ann.get("officialAnnouncementUrl")
        or ann.get("officialUrl")
        or ev_obj.get("officialAnnouncementUrl")
        or ""
    ).strip()
    p = urlparse(url_val) if url_val else None
    check_url = bool(p and p.scheme.lower() == "https" and p.netloc)

    check_identity = bool(
        str(ann.get("id") or "").strip()
        and str(ann.get("campaignId") or ann.get("id") or "").strip()
        and str(ann.get("institutionId") or "").strip()
        and str(ann.get("officialInstitution") or "").strip()
    )

    app_start = ann.get("applicationStartDateIso") or ann.get("applicationStart")
    app_end = ann.get("applicationDeadlineIso") or ann.get("applicationEnd")
    dyn_state = compute_campaign_state(
        app_start=app_start,
        app_end=app_end,
        now_iso=now_iso,
        title=str(ann.get("title") or ""),
        announcement_event=str(ann.get("announcementEvent") or "UNKNOWN"),
        explicit_state=ann.get("campaignState"),
    )
    deadline_honest = not (bool(ann.get("deadlineTimeVerified")) and not _has_explicit_time(app_end))
    check_dates = bool(
        _parse_iso_dt(app_start) is not None
        and _parse_iso_dt(app_end, end_of_day=True) is not None
        and dyn_state == "APPLICATION_OPEN"
        and deadline_honest
    )

    top_ts = ann.get("lastVerifiedIso")
    nested_ts = ev_obj.get("verificationTimestampIso")
    top_dt = _parse_iso_dt(top_ts) if _is_valid_iso_timestamp(top_ts) else None
    nested_dt = _parse_iso_dt(nested_ts) if _is_valid_iso_timestamp(nested_ts) else None
    if top_dt and nested_dt:
        check_timestamp = (top_dt.astimezone(timezone.utc) == nested_dt.astimezone(timezone.utc))
    else:
        check_timestamp = False

    instr_val = (
        str(ann.get("applicationInstructions") or "").strip()
        or str(ev_obj.get("applicationInstructions") or "").strip()
        or str(ann.get("applicationChannel") or "").strip()
        or str(ann.get("officialApplicationUrl") or "").strip()
    )
    check_instructions = bool(instr_val)

    ann_ev = str(ann.get("announcementEvent") or "UNKNOWN")
    ver_status = str(ann.get("verificationStatus") or "").upper()
    kpss_rule = str(ev_obj.get("kpssRuleType") or "").upper()
    kpss_inferred_invalid = (
        kpss_rule == "KPSS_FREE_VERIFIED"
        and not (ev_obj.get("rankingRuleNote") or ev_obj.get("officialAnnouncementUrl"))
    )
    check_classification = bool(
        ann_ev == "ORIGINAL_RECRUITMENT"
        and ann_ev not in EXCLUDED_NON_RECRUITMENT_EVENTS
        and ver_status != "REVIEW_REQUIRED"
        and not kpss_inferred_invalid
    )

    raw_quota = ann.get("totalQuota")
    quota_ev = ev_obj.get("quotaEvidence") if isinstance(ev_obj.get("quotaEvidence"), dict) else None
    if raw_quota is not None:
        try:
            q_int = int(raw_quota)
            check_quota = q_int > 0
            if quota_ev and quota_ev.get("totalQuota") is not None:
                check_quota = check_quota and (int(quota_ev["totalQuota"]) == q_int)
        except (TypeError, ValueError):
            check_quota = False
    else:
        check_quota = True

    checks = {
        "officialHttpsUrl": check_url,
        "recruitmentIdentity": check_identity,
        "verifiedApplicationDates": check_dates,
        "genuineVerifiedTimestamp": check_timestamp,
        "applicationInstructions": check_instructions,
        "verifiedClassification": check_classification,
        "quotaEvidenceValid": check_quota,
    }
    failed = [k for k, ok in checks.items() if not ok]
    return {
        "passed": len(failed) == 0,
        "checks": checks,
        "failedChecks": failed,
        "evaluatedState": dyn_state,
    }


def evaluate_recruitment_evidence(
    title: str,
    institution: str,
    source_id: str = "",
    body_snippet: str = "",
    occupation: str = "",
    legal_basis: str = "",
    url: str = "",
    official_documents: list[str] | None = None,
    application_instructions: str = "",
    eligibility_requirements: str = "",
    app_start: str | None = None,
    app_end: str | None = None,
    quota: int | None = None,
    recruitment_references: list[str] | None = None,
    parent_announcement_id: str | None = None,
    previous_deadline: str | None = None,
    deadline_changed: bool | None = None,
    now_iso: str | None = None,
    explicit_campaign_state: str | None = None,
) -> dict[str, Any]:
    """Tam kanıt zinciriyle Aşama 5.4.3 evrensel sınıflandırma çıktısı üretir."""
    inst_id, inst_name = normalize_institution(institution, source_id)
    eff_deadline_changed = deadline_changed
    if eff_deadline_changed is None and previous_deadline and app_end:
        prev_dt = _parse_iso_dt(previous_deadline, end_of_day=True)
        new_dt = _parse_iso_dt(app_end, end_of_day=True)
        if prev_dt and new_dt:
            eff_deadline_changed = (new_dt != prev_dt)

    event = classify_announcement_event(
        title,
        body_snippet,
        url=url,
        official_documents=official_documents,
        application_instructions=application_instructions,
        eligibility_requirements=eligibility_requirements,
        app_start=app_start,
        app_end=app_end,
        quota=quota,
        recruitment_references=recruitment_references,
        parent_announcement_id=parent_announcement_id,
        deadline_changed=eff_deadline_changed,
    )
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

    universal_cat = map_universal_category(title, event, c_state, body_snippet)

    legacy_type = EVENT_TO_LEGACY_TYPE.get(event, "UNKNOWN_REVIEW_REQUIRED")
    if event == "ORIGINAL_RECRUITMENT":
        if c_state == "APPLICATION_OPEN":
            legacy_type = "APPLICATION_OPEN"
        elif c_state == "UPCOMING":
            legacy_type = "APPLICATION_UPCOMING"
        elif c_state == "APPLICATION_CLOSED":
            legacy_type = "APPLICATION_CLOSED"

    is_active_opportunity = (event == "ORIGINAL_RECRUITMENT" and c_state == "APPLICATION_OPEN")
    can_notify_new_opportunity = is_active_opportunity

    matched_signals: list[str] = []
    low_t = tr_lower(title or "")
    if _INTERNAL_TRANSFER_RE.search(low_t):
        matched_signals.append("internal_transfer_pattern")
    if _INTERNAL_APPOINTMENT_RE.search(low_t):
        matched_signals.append("internal_appointment_pattern")
    if _EXISTING_EMPLOYEE_NOTICE_RE.search(low_t):
        matched_signals.append("existing_employee_notice_pattern")
    if _UNRELATED_LEGISLATION_RE.search(f"{low_t} {tr_lower((body_snippet or '')[:600])}"):
        matched_signals.append("unrelated_legislation_pattern")
    if _DEADLINE_EXT_RE.search(low_t):
        matched_signals.append("deadline_extension_pattern")
    if _RECRUITMENT_CAMPAIGN_REF_RE.search(low_t):
        matched_signals.append("recruitment_campaign_ref")
    if _GENERIC_INFO_PAGE_RE.search(low_t.rstrip(" .…:")):
        matched_signals.append("generic_info_page_pattern")
    if app_start and app_end:
        matched_signals.append("has_application_dates")
    if quota and quota > 0:
        matched_signals.append("has_quota")
    if parent_announcement_id:
        matched_signals.append("has_parent_campaign")
    if eff_deadline_changed is True:
        matched_signals.append("deadline_actually_changed")

    triage_disp, triage_reason = classify_triage_disposition(
        {
            "title": title,
            "officialAnnouncementUrl": url,
            "announcementEvent": event,
            "campaignState": c_state,
            "employmentType": emp_type,
            "parentAnnouncementId": parent_announcement_id,
            "applicationStart": app_start,
            "applicationEnd": app_end,
            "totalQuota": quota,
            "applicationInstructions": application_instructions,
        },
        now_iso=now_iso,
    )

    return {
        "institutionId": inst_id,
        "officialInstitution": inst_name,
        "employmentType": emp_type,
        "recruitmentMethod": method,
        "announcementEvent": event,
        "universalCategory": universal_cat,
        "campaignState": c_state,
        "announcementType": legacy_type,
        "triageDisposition": triage_disp,
        "quarantineReason": triage_reason if triage_disp.startswith(("QUARANTINE_", "REVIEW_")) else None,
        "classificationRulesVersion": CLASSIFICATION_RULES_VERSION,
        "classificationEvidence": {
            "rulesVersion": CLASSIFICATION_RULES_VERSION,
            "matchedSignals": matched_signals,
            "hasOfficialDocuments": bool(official_documents),
            "hasApplicationInstructions": bool(application_instructions),
            "hasEligibilityRequirements": bool(eligibility_requirements),
            "hasParentCampaignLink": bool(parent_announcement_id),
            "deadlineChanged": eff_deadline_changed,
        },
        "isActiveOpportunity": is_active_opportunity,
        "canNotifyNewOpportunity": can_notify_new_opportunity,
        "isFollowUpEvent": event in FOLLOW_UP_EVENTS,
        "isExcludedNonRecruitment": event in EXCLUDED_NON_RECRUITMENT_EVENTS,
    }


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
    *,
    url: str = "",
    official_documents: list[str] | None = None,
    application_instructions: str = "",
    eligibility_requirements: str = "",
    quota: int | None = None,
    recruitment_references: list[str] | None = None,
    parent_announcement_id: str | None = None,
    previous_deadline: str | None = None,
    deadline_changed: bool | None = None,
) -> dict[str, Any]:
    """Geriye uyumlu üst düzey sınıflandırma arayüzü (Aşama 5.4.3 kurallarını kullanır)."""
    return evaluate_recruitment_evidence(
        title=title,
        institution=institution,
        source_id=source_id,
        body_snippet=body_snippet,
        occupation=occupation,
        legal_basis=legal_basis,
        url=url,
        official_documents=official_documents,
        application_instructions=application_instructions,
        eligibility_requirements=eligibility_requirements,
        app_start=app_start,
        app_end=app_end,
        quota=quota,
        recruitment_references=recruitment_references,
        parent_announcement_id=parent_announcement_id,
        previous_deadline=previous_deadline,
        deadline_changed=deadline_changed,
        now_iso=now_iso,
        explicit_campaign_state=explicit_campaign_state,
    )
