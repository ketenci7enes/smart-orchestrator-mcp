# Smart Multi-Model Orchestrator MCP

Antigravity üst katman (Neon / Carbon) kotasını korumak için tasarlanmış, bilgisayardaki **tüm dosya ve klasörlerde global çalışan** hibrit orkestratör MCP sunucusu.

## Mimari Katmanlar
1. **Üst Yönetici (Neon / Carbon / Hydrogen - Antigravity Ana Oturum):** Mimari karar ve son incelemeyi yapar; ham dosya okumaz.
2. **Karar & Kalite Kapısı (TypeSafe Jev - OpenRouter `/api/alpha/decisions`):**
   - Girişte `choice` + `score` + `noul` ile görevi analiz eder (~100ms).
   - Çıkışta üretilen `git diff`'i `noul` olasılık kapısıyla denetler (ERNIE için sıkı `0.75`, DeepSeek için `0.55` eşik).
3. **Hızlı Öncü & Keşif İşçisi (Baidu ERNIE-5.5-Flash-Preview Free - OpenRouter):**
   - `scout_symbols` mimari özetlerini ve tek dosyalı basit/mekanik görevleri (`complexity = 0`) ~3–4 saniyede ücretsiz (`\$0`) tamamlar.
   - AST kontrolü, `verify_cmd` veya sıkı `0.75` Jev kalite kapısından geçemezse anında **atomik rollback** yapılır ve görev otomatik olarak DeepSeek'e devredilir.
4. **Güvenilir Çekirdek İşçi (DeepSeek v4.1 Flash - EVREN SAYZEK `https://evren-llmapi.ssyz.org.tr/v1`):**
   - Gerçek iş mantığı, algoritma, validasyon ve hata düzeltme görevlerini doğrudan üstlenir; ayrıca ERNIE'nin devrettiği işleri tamamlar.
5. **Orta/Üst Yerleşik İşçi (Antigravity `invoke_subagent` `pro` / `flash`):**
   - Harici API anahtarı gerektirmeden, 4+ dosyalı karmaşık işleri sıkıştırılmış AST paketiyle devralır.

## Kurulum (Tek Adım: API Anahtarlarını Girin)
[`.env.example`](./.env.example) dosyasını kopyalayıp `.env` olarak kaydedin ve anahtarlarınızı doldurun (yeniden başlatma gerekmez, anında algılanır):

```env
OPENROUTER_API_KEY=sk-or-v1-...
EVREN_API_KEY=...
```

## Sunulan MCP Araçları
- `orchestrator_status`: Anahtar durumu, aktif modeller ve tasarruf edilen tahmini token sayacı.
- `smart_skeleton`: Tree-sitter AST tabanlı, %0 halüsinasyonlu dosya iskeleti ve sembol çıkarıcı (~%85 token tasarrufu).
- `scout_symbols`: Paralel klasör tarama + AST kapsam çıkarma + Jev alaka filtresi + isteğe bağlı DeepSeek mimari özeti.
- `route_and_execute`: Jev yönlendirme + DeepSeek atomik yama + test/AST doğrulama + otomatik alt ajan yükseltme paketi.
- `delegate_parallel`: Dosya kilitlemeli (`asyncio.Lock`) paralel görev yürütücü.
- `silent_verify`: Başarılı derleme/test loglarını yutan (`PASS`), hata durumunda yalnızca ilgili hata satırlarını süzen doğrulayıcı.
