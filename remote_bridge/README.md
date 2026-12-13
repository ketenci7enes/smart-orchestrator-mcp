# Smart Orchestrator MCP — Gemini Web Remote Bridge

Bu köprü (`remote_bridge`), `smart-orchestrator-mcp` sunucusunu yerel Antigravity kurulumunu bozmadan **`gemini.google.com` (Gemini Web)** üzerinden uzaktan MCP aracı olarak kullanabilmenizi sağlar.

---

## Çalışma Modları / Operating Modes

1. **Antigravity Local `stdio` Modu (Dokunulmadı / 100% Untouched)**
   - Standart `python server.py` (`stdio`) akışı tamamen aynı kalır ve Antigravity içinde token tasarrufu sağlamaya devam eder.
2. **Gemini Web Remote Modu (`remote_bridge\start_gemini_web.ps1`)**
   - Antigravity ile aynı anda (**paralel**) veya tek başına (**standalone**) çalışabilir.
   - Akış: `gemini.google.com` ➔ HTTPS Tunnel ➔ `oauth_proxy.py` (`127.0.0.1:8765`) ➔ `server.py --mode http` (`127.0.0.1:8766`).

---

## Hızlı Başlangıç / Quick Start

### Seçenek 1: Cloudflare Quick Tunnel (Anında, Sıfır Kurulum / Instant, Zero Setup)

Geçici bir `https://*.trycloudflare.com/mcp` adresi üretir; hesap veya domain gerektirmez.

```powershell
.\remote_bridge\start_gemini_web.ps1
```

Script başladığında terminalde iki kritik bilgi yazdırılır:
- **`OWNER CODE`**: OAuth onay ekranında yetkilendirme için gireceğiniz sahip kodu.
- **`PUBLIC MCP URL`**: `https://<random>.trycloudflare.com/mcp`

---

### Seçenek 2: Cloudflare Named Tunnel (Kalıcı URL / Permanent URL)

Kendi domaininizle sabit bir URL kullanmak için `cloudflared` named tunnel'ınızı `http://127.0.0.1:8765` adresine yönlendirin ve köprüyü `-Tunnel none` ile başlatın:

```powershell
.\remote_bridge\start_gemini_web.ps1 -Tunnel none -PublicBaseUrl "https://mcp.yourdomain.com"
```

---

### Seçenek 3: Tailscale Funnel (Kalıcı `*.ts.net` URL / Permanent `*.ts.net` URL)

Tailscale hesabınızla kalıcı bir HTTPS endpoint açmak için:

1. Köprüyü tünel olmadan başlatın:
   ```powershell
   .\remote_bridge\start_gemini_web.ps1 -Tunnel none -PublicBaseUrl "https://<machine-name>.<tailnet>.ts.net"
   ```
2. Ayrı bir terminalde `8765` portunu Funnel ile yayınlayın:
   ```powershell
   tailscale funnel 8765
   ```

---

## `gemini.google.com` Bağlantısı / Connecting to Gemini Web

1. Script çıktısındaki **`PUBLIC MCP URL`** (`https://<host>/mcp`) adresini kopyalayın.
2. `gemini.google.com` üzerinde MCP / Connectors ayarlarından yeni bir uzak MCP sunucusu ekleyin ve `https://<host>/mcp` URL'sini yapıştırın.
3. Açılan OAuth yetkilendirme ekranında terminalde yazdırılan **`OWNER CODE`** değerini girerek erişimi onaylayın.
4. İşiniz bittiğinde terminalde **`Ctrl+C`** ile tüm alt süreçleri (`server.py`, `oauth_proxy.py`, `cloudflared`) temiz bir şekilde kapatabilirsiniz.

---

## Güvenlik Notları / Security Notes

- **Localhost-Only Upstream**: `server.py --mode http` yalnızca `127.0.0.1` arayüzünü dinler; dış ağa doğrudan açılmaz. Tüm dış istekler önce `oauth_proxy.py` OAuth katmanından geçer.
- **`owner_code` Onayı**: Yetkisiz üçüncü kişilerin OAuth token almasını engellemek için yeni istemci yetkilendirmeleri `$env:USERPROFILE\.config\smart-orchestrator-bridge\owner_code` dosyasındaki kodun girilmesini gerektirir.
- **Token İptali / Revoking Access**: Verilmiş tüm OAuth token'larını ve istemci kayıtlarını iptal etmek için durum dosyasını silmeniz yeterlidir:
  - Windows: `%USERPROFILE%\.config\smart-orchestrator-bridge\state.json`
  - Linux/macOS: `~/.config/smart-orchestrator-bridge/state.json`
