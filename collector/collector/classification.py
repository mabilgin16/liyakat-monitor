"""Aşama 5.3: Deterministik, kanıta dayalı kamu duyuru sınıflandırma sistemi.

Duyuru türü (`announcement_type`) ile başvuru yaşam döngüsü (`lifecycle_state`)
KESİN OLARAK birbirinden ayrılır.

Kural: Kura duyurusu, sınav/mülakat sonucu, evrak teslim duyurusu, tercih süresi uzatma
veya ilgisiz haber ASLA yeni açık kadro/pozisyon oluşturmaz.
"""

from __future__ import annotations

import re
from typing import Any

# Tüm 20 desteklenen duyuru türü (Aşama 5.3 zorunlu sözleşmesi)
ANNOUNCEMENT_TYPES = (
    "NEW_RECRUITMENT",
    "APPLICATION_OPEN",
    "APPLICATION_UPCOMING",
    "APPLICATION_CLOSED",
    "DEADLINE_EXTENSION",
    "CORRECTION_NOTICE",
    "APPLICATION_CANCELLED",
    "APPLICATION_RESULTS",
    "EXAM_ANNOUNCEMENT",
    "EXAM_RESULTS",
    "INTERVIEW_ANNOUNCEMENT",
    "INTERVIEW_RESULTS",
    "LOTTERY_ANNOUNCEMENT",
    "LOTTERY_RESULTS",
    "FINAL_PLACEMENT_RESULTS",
    "RESERVE_CANDIDATE_NOTICE",
    "DOCUMENT_SUBMISSION_NOTICE",
    "GENERAL_INFORMATION",
    "UNRELATED_NEWS",
    "UNKNOWN_REVIEW_REQUIRED",
)

# Yalnızca bu türler yeni açık alım / pozisyon kaydı üretebilir
POSITION_CREATING_TYPES = frozenset({
    "NEW_RECRUITMENT",
    "APPLICATION_OPEN",
    "APPLICATION_UPCOMING",
})

# Bildirim politikası grupları
OPPORTUNITY_NOTIFICATION_TYPES = frozenset({
    "NEW_RECRUITMENT",
    "APPLICATION_OPEN",
    "APPLICATION_UPCOMING",
})
UPDATE_NOTIFICATION_TYPES = frozenset({
    "DEADLINE_EXTENSION",
    "CORRECTION_NOTICE",
    "APPLICATION_CANCELLED",
})
NON_RECRUITMENT_EXCLUDED_TYPES = frozenset({
    "UNRELATED_NEWS",
    "GENERAL_INFORMATION",
})

# Tarihçe/sonuç/kura/evrak bildirimleri: arşivlenebilir ama YENİ alım pozisyonu oluşturmaz
SUBSEQUENT_NOTICE_TYPES = frozenset({
    "DEADLINE_EXTENSION",
    "CORRECTION_NOTICE",
    "APPLICATION_CANCELLED",
    "APPLICATION_RESULTS",
    "EXAM_ANNOUNCEMENT",
    "EXAM_RESULTS",
    "INTERVIEW_ANNOUNCEMENT",
    "INTERVIEW_RESULTS",
    "LOTTERY_ANNOUNCEMENT",
    "LOTTERY_RESULTS",
    "FINAL_PLACEMENT_RESULTS",
    "RESERVE_CANDIDATE_NOTICE",
    "DOCUMENT_SUBMISSION_NOTICE",
})

_NAV_NOISE_TITLES = {
    "personel temini",
    "personel başkanlığı",
    "kurumdışı kamu işçi alım ilanları",
    "kamu memur alım ilanları",
    "doğrudan temin ilanları",
    "basın duyuruları",
    "duyurular",
    "ilanlar",
    "başvuru kılavuzu",
    "aday işlemleri sistemi",
}


def tr_lower(raw: str) -> str:
    """Türkçe duyarlı küçük harfe çevirme (İ->i, I->ı)."""
    return (raw or "").replace("İ", "i").replace("I", "ı").lower()


# Öncelik sıralı deterministik regex kuralları (en özgül -> en genel)
_UNRELATED_NEWS_RE = re.compile(
    r"(son\s+yolculuğuna\s+uğurland|cenaze|vefat|başsağlığı|taziye|defnedildi|"
    r"merhum\b|merhume\b|ebediyete|rahmet\s+diliyoruz|allah'tan\s+rahmet|"
    r"ziyaret\s+etti|toplantı\s+yapıldı|çalıştay|sempozyum|konferans|"
    r"atatürk\s+ve|kurban\s+bayram|ramazan\s+bayram|kutlama\s+mesaj|tören|"
    r"doğrudan\s+temin|mal\s+alım|hizmet\s+alım\s+ihale|yapım\s+işi|"
    r"dns\s+güvenlik|yazılım\s+alım|ekipman\s+alım|araç\s+kiralama|ihale\s+ilan|ihale\s+sonuç|satın\s+alma|"
    r"operasyon|ele\s+geçirildi|gözaltına\s+alındı|tutuklandı|trafik\s+kaza)",
    re.I,
)
_INTERNAL_PROMOTION_RE = re.compile(
    r"(görevde\s+yükselme|unvan\s+değişikliği|kurum\s+içi\s+atama|yer\s+değiştirme\s+kurası|"
    r"tayin\s+duyurusu|naklen\s+atama\s+sonuç)",
    re.I,
)
_CANCELLED_RE = re.compile(
    r"(ilanın\s+iptal|alımın\s+iptal|sınavın\s+iptal|yerleştirmenin\s+iptal|"
    r"başvurunun\s+iptal|\biptal\s+edilmiştir\b|\biptal\s+duyurusu\b)",
    re.I,
)
_DEADLINE_EXT_RE = re.compile(
    r"(süre(?:si|nin|lerin)?\s+uzat|süre\s+uzatım|son\s+başvuru\s+tarih.{0,20}uzat|"
    r"tercih\s+işlemler.{0,25}uzat|tercih\s+süre.{0,20}uzat|başvuru\s+süre.{0,20}uzat|"
    r"ek\s+süre\s+veril|tarihine\s+kadar\s+uzat)",
    re.I,
)
_CORRECTION_RE = re.compile(
    r"(düzeltme\s+(?:ilan|duyuru)|zeyilname|revize\s+(?:ilan|duyuru|kılavuz)|"
    r"güncelleme\s+duyurusu|ek\s+duyuru|hata\s+düzeltme|değişiklik\s+duyurusu)",
    re.I,
)
_RESERVE_RE = re.compile(
    r"(yedek\s+aday|yedekten\s+yerleştir|yedek\s+çağrı|yedek\s+liste)",
    re.I,
)
_DOC_SUBMISSION_RE = re.compile(
    r"(evrak\s+teslim|belge\s+teslim|atamaya\s+esas\s+belge|istenilen\s+belge|"
    r"göreve\s+başlama\s+için\s+gerekli|güvenlik\s+soruşturma.{0,20}form)",
    re.I,
)
_LOTTERY_RESULT_RE = re.compile(
    r"(kura\s+sonuç|kura\s+sonucu|noter\s+kura.{0,20}sonuç|kura\s+çekim.{0,20}sonuç|"
    r"kura\s+ile\s+belirlenen.{0,20}liste)",
    re.I,
)
_LOTTERY_ANN_RE = re.compile(
    r"(kura\s+(?:duyuru|çekim|çekiliş|tarih|işlem|yeri|takvim|liste)|noter\s+kurası|"
    r"kura\s+ile\s+alınacak.{0,30}kura\s+duyuru|daimi\s+işçi.{0,25}kura\s+duyuru|"
    r"işçi\s+alım.{0,25}kura\s+(?:duyuru|çekim|çekiliş))",
    re.I,
)
_FINAL_PLACEMENT_RE = re.compile(
    r"(yerleştirme\s+sonuç|yerleştirme\s+sonucu|nihai\s+başarı\s+liste|"
    r"ataması\s+yapılan|asıl\s+(?:ve\s+yedek\s+)?aday\s+liste|kesin\s+yerleştirme|"
    r"göreve\s+başlama\s+duyurusu|sayısal\s+bilgiler)",
    re.I,
)
_INTERVIEW_RESULT_RE = re.compile(
    r"((?:sözlü\s+sınav|mülakat)\s+sonuç|(?:sözlü|mülakat)\s+değerlendirme\s+sonuç)",
    re.I,
)
_INTERVIEW_ANN_RE = re.compile(
    r"((?:sözlü\s+sınav|mülakat)\s+(?:duyuru|takvim|tarih|yer|giriş)|"
    r"sözlü\s+sınava\s+girmeye\s+hak\s+kazanan|mülakata\s+girmeye\s+hak\s+kazanan|"
    r"mülakat\s+çağrı|fiziki\s+yeterlilik\s+(?:sınav|parkur)\s+(?:duyuru|tarih))",
    re.I,
)
_EXAM_RESULT_RE = re.compile(
    r"(sınav\s+sonuç|yazılı\s+sınav\s+sonuç|itiraz\s+sonuç|soru\s+ve\s+cevap|"
    r"cevap\s+anahtar|sonuçları\s+açıklandı|sonuçları\s+belli\s+oldu)",
    re.I,
)
_EXAM_ANN_RE = re.compile(
    r"(sınav\s+(?:duyuru|tarih|takvim|giriş\s+belge|yeri)|uygulamalı\s+sınav\s+(?:duyuru|tarih)|"
    r"yazılı\s+sınava\s+girmeye\s+hak\s+kazanan)",
    re.I,
)
_APP_RESULTS_RE = re.compile(
    r"(başvuru\s+(?:değerlendirme\s+)?sonuç|ön\s+değerlendirme\s+sonuç|"
    r"değerlendirme\s+sonuç|kabul\s+edilen\s+başvuru|reddedilen\s+başvuru)",
    re.I,
)
_NEW_RECRUITMENT_RE = re.compile(
    r"(personel\s+alım|mühendis\s+alım|bilişim\s+personeli|muhasebeci\s+alım|uzman\s+yardımcılığı|"
    r"kadro\s+duyurusu|sözleşmeli\s+personel.{0,30}(?:alım|alımı|ilanı|istihdam|tercih\s+kılavuz)|"
    r"öğretim\s+üyesi|öğretim\s+elemanı|memur\s+alım|işçi\s+alım|isci\s+alim|"
    r"sürekli\s+işçi\s+alım|daimi\s+işçi\s+alım|geçici\s+işçi\s+alım|"
    r"yarışma\s+sınavı|ek\s+yerleştirme|kadro\s+ve\s+pozisyonlarına\s+yerleştirme|"
    r"pomem|pmyo|paem|bekçi\s+alım|subay\s+(?:temin|alım)|astsubay\s+(?:temin|alım)|uzman\s+erbaş|sözleşmeli\s+er|"
    r"infaz\s+ve\s+koruma\s+memuru|gümrük\s+muhafaza|tercih\s+kılavuzu|açıktan\s+atama|"
    r"personel\s+temini\s+(?:ilan|başvuru))",
    re.I,
)
_GENERAL_INFO_RE = re.compile(
    r"(hakkında\s+sss|sıkça\s+sorulan|bilgilendirme|basın\s+açıklaması|kılavuz\s+özeti|"
    r"genelge|yönetmelik\s+değişiklik)",
    re.I,
)


def classify_announcement(
    title: str,
    body_snippet: str = "",
    lifecycle_state: str = "DATE_UNKNOWN",
) -> dict[str, Any]:
    """
    Başlık ve kısa gövde metninden deterministik duyuru türünü belirler.
    Döndürülen sözlük `announcement_type`, `lifecycle_state`, `creates_new_position`,
    `notify_policy`, `legacy_listing_kind`, `reason` alanlarını içerir.
    """
    raw_title = (title or "").strip()
    low_t = tr_lower(raw_title)
    low_combined = tr_lower(f"{raw_title} {(body_snippet or '')[:500]}")

    def _result(atype: str, reason: str, legacy_kind: str) -> dict[str, Any]:
        eff_lifecycle = lifecycle_state
        if atype == "APPLICATION_CANCELLED":
            eff_lifecycle = "CANCELLED"
        elif atype in ("UNRELATED_NEWS", "GENERAL_INFORMATION"):
            eff_lifecycle = "NOT_APPLICABLE"
        elif atype == "NEW_RECRUITMENT":
            if lifecycle_state == "ACTIVE":
                atype = "APPLICATION_OPEN"
            elif lifecycle_state == "UPCOMING":
                atype = "APPLICATION_UPCOMING"
            elif lifecycle_state == "CLOSED":
                atype = "APPLICATION_CLOSED"
        notify_policy = (
            "OPPORTUNITY"
            if atype in OPPORTUNITY_NOTIFICATION_TYPES and eff_lifecycle in ("ACTIVE", "UPCOMING")
            else ("UPDATE" if atype in UPDATE_NOTIFICATION_TYPES else "NONE")
        )
        return {
            "announcement_type": atype,
            "lifecycle_state": eff_lifecycle,
            "creates_new_position": atype in POSITION_CREATING_TYPES and eff_lifecycle != "CLOSED",
            "notify_policy": notify_policy,
            "legacy_listing_kind": legacy_kind,
            "reason": reason,
        }

    if not low_t or low_t.rstrip(" .…") in _NAV_NOISE_TITLES:
        return _result("GENERAL_INFORMATION", "navigation_noise", "NAVIGATION_NOISE")

    # 1. İlgisiz haber / taziye / cenaze / ihale — en önce dışla!
    if _UNRELATED_NEWS_RE.search(low_t):
        is_proc = bool(re.search(r"(doğrudan\s+temin|mal\s+alım|hizmet\s+alım\s+ihale|yapım\s+işi|dns\s+güvenlik|yazılım\s+alım|ekipman\s+alım|araç\s+kiralama|ihale\s+ilan|ihale\s+sonuç|satın\s+alma)", low_t, re.I))
        return _result("UNRELATED_NEWS", "matched_unrelated_or_procurement_news", "PROCUREMENT_TENDER" if is_proc else "GENERAL_NEWS")

    # 2. Kurum içi görevde yükselme / naklen atama
    if _INTERNAL_PROMOTION_RE.search(low_t):
        return _result("GENERAL_INFORMATION", "internal_promotion_not_public_recruitment", "INTERNAL_PROMOTION")

    # 3. İptal duyurusu
    if _CANCELLED_RE.search(low_t):
        return _result("APPLICATION_CANCELLED", "cancellation_notice", "EXAM_OR_RESULT")

    # 4. Süre uzatımı / tercih süresi uzatma (ör. CTE 334 sözleşmeli personel tercih uzatma!)
    if _DEADLINE_EXT_RE.search(low_t):
        return _result("DEADLINE_EXTENSION", "deadline_or_preference_extension_notice", "EXAM_OR_RESULT")

    # 5. Düzeltme / zeyilname / revizyon
    if _CORRECTION_RE.search(low_t):
        return _result("CORRECTION_NOTICE", "correction_or_revision_notice", "EXAM_OR_RESULT")

    # 6. Yedek aday çağrısı
    if _RESERVE_RE.search(low_t):
        return _result("RESERVE_CANDIDATE_NOTICE", "reserve_candidate_notice", "EXAM_OR_RESULT")

    # 7. Evrak teslim duyurusu
    if _DOC_SUBMISSION_RE.search(low_t):
        return _result("DOCUMENT_SUBMISSION_NOTICE", "document_submission_notice", "EXAM_OR_RESULT")

    # 8. Kura sonuçları / Kura duyurusu (ör. EGM 16 sürekli işçi kura duyurusu!)
    if _LOTTERY_RESULT_RE.search(low_t):
        return _result("LOTTERY_RESULTS", "lottery_results_notice", "EXAM_OR_RESULT")
    if _LOTTERY_ANN_RE.search(low_t):
        return _result("LOTTERY_ANNOUNCEMENT", "lottery_announcement_not_new_recruitment", "EXAM_OR_RESULT")
    # Genel kura kontrolü: başlıkta "kura" geçip "alım ilanı" geçmiyorsa (örn. "16 Sürekli İşçi Kura Duyurusu")
    if "kura" in low_t and "alım ilanı" not in low_t and "alım duyurusu" not in low_t and "kura ile alım ilanı" not in low_t:
        if any(k in low_t for k in ("çekim", "çekiliş", "tarih", "saat", "duyuru", "yer", "noter")):
            return _result("LOTTERY_ANNOUNCEMENT", "lottery_scheduling_notice", "EXAM_OR_RESULT")

    # 9. Kesin yerleştirme sonuçları
    if _FINAL_PLACEMENT_RE.search(low_t):
        return _result("FINAL_PLACEMENT_RESULTS", "final_placement_results_notice", "EXAM_OR_RESULT")

    # 10. Mülakat sonuç / duyuru
    if _INTERVIEW_RESULT_RE.search(low_t):
        return _result("INTERVIEW_RESULTS", "interview_results_notice", "EXAM_OR_RESULT")
    if _INTERVIEW_ANN_RE.search(low_t):
        return _result("INTERVIEW_ANNOUNCEMENT", "interview_announcement_notice", "EXAM_OR_RESULT")

    # 11. Başvuru sonuç / Sınav sonuç / Sınav duyuru
    if _APP_RESULTS_RE.search(low_t):
        return _result("APPLICATION_RESULTS", "application_results_notice", "EXAM_OR_RESULT")
    if _EXAM_RESULT_RE.search(low_t):
        return _result("EXAM_RESULTS", "exam_results_notice", "EXAM_OR_RESULT")
    if _EXAM_ANN_RE.search(low_t):
        return _result("EXAM_ANNOUNCEMENT", "exam_announcement_notice", "EXAM_OR_RESULT")

    # 12. Yeni / açık kamu personel alımı
    if _NEW_RECRUITMENT_RE.search(low_t):
        return _result("NEW_RECRUITMENT", "matched_public_recruitment_keywords", "RECRUITMENT_ANNOUNCEMENT")

    # 13. Genel bilgilendirme
    if _GENERAL_INFO_RE.search(low_t):
        return _result("GENERAL_INFORMATION", "general_information_notice", "GENERAL_NEWS")

    # Gövde metninde cenaze/taziye geçiyorsa (kısa/belirsiz başlıklarla sızan haberler!)
    if any(k in low_combined for k in ("son yolculuğuna uğurlandı", "başsağlığı dileriz", "cenaze namazı", "vefat etmiştir")):
        return _result("UNRELATED_NEWS", "body_matched_funeral_or_condolence_news", "GENERAL_NEWS")

    return _result("UNKNOWN_REVIEW_REQUIRED", "no_confident_classification_rule", "OTHER")


def link_notice_to_original(
    notice: dict[str, Any],
    existing_announcements: list[dict[str, Any]],
) -> str | None:
    """
    Sonraki bir bildirimi (kura, süre uzatma, düzeltme, evrak teslim, sonuç)
    yeterli kanıt varsa özgün alım ilanına bağlar. Yalnızca kurum adı +
    (dönem kodu VEYA belge no VEYA belirgin sayı + rol) eşleştiğinde bağ kurar.
    """
    ntype = notice.get("announcement_type") or notice.get("announcementType") or ""
    if ntype not in SUBSEQUENT_NOTICE_TYPES:
        return None
    n_inst = tr_lower(notice.get("official_institution") or notice.get("officialInstitution") or "")
    n_title = tr_lower(notice.get("title") or "")
    if not n_inst or not n_title:
        return None

    n_period = re.search(r"kpss[- ]?(20\d{2}\s*/\s*[12])", n_title)
    n_count = re.search(r"\b(\d{1,3}(?:[., ]\d{3})+|\d{1,5})\b", n_title)
    n_role_tokens = {
        tok for tok in re.findall(r"[a-zçğıöşü]{4,}", n_title)
        if tok not in {"duyuru", "duyurusu", "ilan", "ilani", "kura", "sonuc", "sonuclari", "tercih", "uzatildi", "uzatma", "hakkinda", "tarih"}
    }

    best_id: str | None = None
    best_score = 0
    for cand in existing_announcements:
        cid = cand.get("id")
        if not cid or cid == notice.get("id"):
            continue
        c_type = cand.get("announcement_type") or cand.get("announcementType") or "NEW_RECRUITMENT"
        if c_type not in POSITION_CREATING_TYPES and c_type != "APPLICATION_CLOSED":
            continue
        c_inst = tr_lower(cand.get("official_institution") or cand.get("officialInstitution") or "")
        if n_inst != c_inst:
            continue
        c_title = tr_lower(cand.get("title") or "")
        score = 0
        c_period = re.search(r"kpss[- ]?(20\d{2}\s*/\s*[12])", c_title)
        if n_period and c_period and n_period.group(1).replace(" ", "") == c_period.group(1).replace(" ", ""):
            score += 5
        c_count = re.search(r"\b(\d{1,3}(?:[., ]\d{3})+|\d{1,5})\b", c_title)
        if n_count and c_count and re.sub(r"[., ]", "", n_count.group(1)) == re.sub(r"[., ]", "", c_count.group(1)):
            score += 4
        overlap = len(n_role_tokens & set(re.findall(r"[a-zçğıöşü]{4,}", c_title)))
        if overlap >= 2:
            score += 3
        if score >= 5 and score > best_score:
            best_score = score
            best_id = cid
    return best_id
