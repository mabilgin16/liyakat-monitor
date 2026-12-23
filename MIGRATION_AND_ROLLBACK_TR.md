# Aşama 5.3 Geçiş ve Geri Alma (Rollback) Planı

## Geçiş Adımları
1. `FILE_CHANGES_STAGE5_3.md` dosyasındaki eklenen ve değiştirilen dosyaları `mabilgin16/liyakat-monitor` reposunun `main` dalına aktarın.
2. Mevcut GitHub Secrets (`LIYAKAT_MANIFEST_SIGNING_PRIVATE_KEY_PEM`, `LIYAKAT_MANIFEST_PUBLIC_KEY_PEM`) değerlerine dokunmayın.
3. İlk çalıştırmayı `workflow_dispatch` üzerinden `mode=validate_only` ve `publish_release=false` olarak başlatın.
4. Üretilen `liyakat-snapshot-dist.zip` artifact'ını yerel açık anahtarınızla doğrulayın.
5. `collector/data/source_audit_stage5_3.json` raporunu inceleyin; `8.939` Sağlık Bakanlığı ilanının `8939` (`ANNOUNCEMENT_TOTAL`) olarak okunduğunu ve ilgisiz haber/kura/süre uzatmalarının yeni kadro üretmediğini teyit edin.

## Geri Alma (Rollback)
- Önceki commit (`8c219ed`) değiştirilmez; gerekirse `git revert <stage5.3-commit>` ile geri dönebilirsiniz.
- Android uygulaması Room `MIGRATION_8_9` ile veri kaybı olmadan yükseltme yapar; imzasız veya hatalı SHA-256'lı uzak güncellemeleri reddederek önceki veriyi korur.
