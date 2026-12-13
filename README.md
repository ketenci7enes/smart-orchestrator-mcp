# Smart Multi-Model Orchestrator MCP

Antigravity üst katman (**Neon / Carbon / Hydrogen**) bağlam ve `/limit` yükünü azaltmak için tasarlanmış, bilgisayardaki tüm proje ve klasörlerde global çalışan hibrit orkestratör MCP sunucusu.

![Smart Orchestrator — Token & /limit Dashboard](docs/images/dashboard.png)

---

## Gerçekçi `/limit` Koruması: Neyi Ölçer, Neyi Ölçmez?

> [!NOTE]
> Bu proje **Antigravity'nin gizli `/limit` tavanını veya kalan yüzdeyi okumaz** (böyle bir resmi API yoktur). Bunun yerine, MCP araçları sayesinde **ana modele (Neon/Carbon/Hydrogen) girmekten kurtarılan ham bağlam yükünü** ölçer ve SQLite (`data/telemetry.db`) üzerinde kalıcı olarak izler.

### Nasıl Hesaplanır?
1. **Çevrimdışı Token Tahmini (`estimate_tokens`):** Ağ çağrısı yapmadan deterministik tahmin üretir:
   `token ≈ (karakter / 3.8 + kelime_ve_noktalama × 0.85) / 2`
2. **Aşama Tasarrufu:**
   - `raw_tokens_avoided`: MCP kullanılmasaydı ana sohbete girecek **ham** içeriğin tahmini token'ı (tam kod dosyaları, ham Firecrawl web çıktısı, `npm test` / build logları, stack trace dosyaları).
   - `returned_tokens`: MCP'nin süzüp ana modele **gerçekte geri döndürdüğü** kompakt AST iskeleti / özetin token'ı.
   - `saved_tokens = max(0, raw_tokens_avoided - returned_tokens)`
3. **5 Saatlik (`5h`) ve 7 Günlük (`7d`) Pencereler:**
   - **Yük Çarpanı (`load_multiplier = raw_tokens / returned_tokens`):** *"MCP olmasaydı aynı işler için ana modele kaç kat daha fazla bağlam yükü binecekti?"* oranını gösterir (ör. `2.8x`).
   - **Dış API Maliyeti:** Jev, Muse Ember 1.1 / ERNIE ve DeepSeek çağrılarında API'den dönen gerçek `prompt_tokens` / `completion_tokens` ve `cost_usd` değerleri toplanır.

### Neyi Kapsamaz?
- Antigravity'nin kendi sistem prompt'unu ve sohbet geçmişini,
- `smart-orchestrator` dışında doğrudan çağrılan `read_file` / `run_command` çıktılarının bağlam maliyetini,
- Sağlayıcı tarafındaki gerçek kalan kota yüzdesini.

---

## Ölçülen Gerçek Kullanım Özeti (670 Olaylık Kayıt)

| Metrik | Ölçülen Değer | Açıklama |
|---|---|---|
| **Toplam Korunan Bağlam** | **2.064.829 token (`%65.6`)** | 3.147.792 ham token yerine 1.229.502 kompakt dönüş |
| **Son 7 Gün Yük Çarpanı** | **`2.8x`** (`+1.868.054` token) | MCP olmasaydı 7 günde ~2.8 kat daha hızlı bağlam şişmesi |
| **Son 5 Saat Yük Çarpanı** | **`2.68x`** (`+18.542` token) | Kısa pencerede korunan bağlam yükü |
| **Jev Yönlendirme Maliyeti** | **`$0.00735`** (195 çağrı) | Görev analizi ve diff kalite kapısı toplam maliyeti |
| **En Büyük Tasarruf Kaynağı** | `smart_skeleton` (`+798.192`) | Tree-sitter AST ile dosya iskeleti çıkarımı (0 dış API token'ı) |

---

## Mimari Akış

```mermaid
flowchart LR
    A["Ana Model (Neon / Carbon / Hydrogen)"] -->|"1. Sembol & AST İsteği"| B["scout_symbols / smart_skeleton (0-token AST)"]
    A -->|"2. Kodlama Görevi"| C["route_and_execute / delegate_parallel"]
    C --> D{"TypeSafe Jev Karar"}
    D -->|"Basit / Öncü (Free)"| E["Muse Ember 1.1 (:free)"]
    D -->|"Çekirdek / Fallback"| F["DeepSeek v4.1 Flash / NVIDIA NIM / Gemini Flash"]
    E & F --> G{"Jev Diff Gate + silent_verify"}
    G -->|"Geçti"| H["Ana Modele Yalnızca Kısa Özet (~%65+ tasarruf)"]
    G -->|"Karmaşık (4+ dosya)"| I["Antigravity Subagent Paketi"]
```

### Katmanlar
1. **Üst Yönetici (Neon / Carbon / Hydrogen):** Mimari karar ve son incelemeyi yapar; ham dosya ve uzun test logu okumaz.
2. **Karar & Kalite Kapısı (TypeSafe Jev — OpenRouter `/api/alpha/decisions`):** Görevi yönlendirir ve üretilen diff'i kalite eşiğiyle denetler.
3. **Ücretsiz Öncü & Doküman Damıtıcı (`meta/muse-ember-1.1:free` — OpenRouter):** `4a` öncü kodlama, `smart_web_research` (80k karakter Firecrawl damıtma) ve `smart_debug_trace` aşamalarında birincil ücretsiz katmandır; `429` cooldown durumunda otomatik fallback yapar.
4. **Çekirdek & Yedek İşçiler:** EVREN `deepseek-v4.1-flash`, NVIDIA NIM (`nemotron-3-ultra-550b-a55b`, `poolside/laguna-xs-2.1`) ve Gemini Flash yedek zinciri.
5. **Yerleşik Alt Ajan Devri (`invoke_subagent`):** Karmaşık işlerde sıkıştırılmış AST paketi üretir.

---

## Kurulum

[`.env.example`](./.env.example) dosyasını kopyalayıp `.env` olarak kaydedin ve anahtarlarınızı doldurun (yeniden başlatma gerekmeden algılanır):

```env
OPENROUTER_API_KEY=sk-or-v1-...
EVREN_API_KEY=...
FIRECRAWL_API_KEY=fc-...
```

---

## Sunulan MCP Araçları

- `orchestrator_status`: Anahtar durumu, aktif modeller ve aşama bazlı tasarruf özeti.
- `open_dashboard`: Etkileşimli **Token & `/limit` Dashboard** MCP App arayüzünü açar.
- `smart_skeleton`: Tree-sitter AST tabanlı dosya iskeleti ve odak sembol/satır çıkarıcı (`0` API token'ı).
- `scout_symbols`: Paralel klasör tarama + AST kapsam çıkarma + Jev alaka filtresi.
- `route_and_execute` / `delegate_parallel`: Jev yönlendirme + atomik yama + test/AST doğrulama + alt ajan paketi.
- `silent_verify`: Başarılı build/test loglarını yutup `PASS` döner; hata durumunda yalnızca ilgili satırları süzer.
- `smart_web_research`: Firecrawl v2 arama/kazıma çıktısını damıtılmış kısa teknik özete çevirir.
- `smart_debug_trace`: Stack trace karelerini ve ilgili AST kapsamlarını çıkarıp kök neden özeti üretir.
- `smart_git_ship`: Secret taraması + gürültüsüz diff + commit/PR metni + push iş akışı.
- `load_spec`: Büyük `.md` plan/şartname dosyalarını önbellekli kompakt özete çevirir.

---

## İsteğe Bağlı Mod: Gemini Web Remote Bridge

Antigravity `stdio` modunu (`python server.py`) hiç bozmadan, `smart-orchestrator` araçlarını **Gemini Web (`gemini.google.com`)** üzerinden kullanmak isterseniz [`remote_bridge/README.md`](./remote_bridge/README.md) rehberine bakabilirsiniz (`--mode http` + OAuth 2.0 Proxy + Tailscale Funnel / Cloudflare Tunnel).
