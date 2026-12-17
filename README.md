# Claude Office Gateway

A macOS desktop app that lets the **Claude for Microsoft 365 add-in** — the WebView
running inside PowerPoint, Word and Excel — use **MiniMax, or any other
Anthropic-compatible API**, as its inference backend.

It ships its own Python and Tcl/Tk, so **no development environment has to be
installed on your Mac**. The build is a universal app that runs on **both Apple
Silicon and Intel**.

> The app UI is in Traditional Chinese; this README is the English reference.
> See [README.zh-TW.md](README.zh-TW.md) for the original Chinese version.
> The detailed documents under [`docs/`](docs/) are also in Traditional Chinese.

---

## 1. Quick start (on one Mac)

1. Download or copy `Claude Office Gateway.app` into **Applications**.
2. Open the app → **API 設定 (API Settings)** → add a profile:
   - **名稱 (Name)**: e.g. `MiniMax`
   - **Base URL**: `https://api.minimax.cn/anthropic` (depends on your provider —
     **do not add `/v1`**)
   - **模型 ID (Model ID)**: e.g. `MiniMax-M2.7`
   - **API Key**: paste it, then press **儲存金鑰 (Save Key)**
3. On the **連線與操作 (Connection & Operations)** tab, press, in order:
   **產生憑證 (Generate certificate) → 安裝信任（系統金鑰鏈）(Install trust into the
   system keychain) → 啟動 Gateway (Start gateway) → 自我檢查 (Self-check)**.
4. Back on the **總覽 (Overview)** tab, copy the **Gateway URL** and the
   **Gateway Token**.
5. In the add-in's sign-in screen choose **Cloud provider or gateway → Gateway**,
   then paste the Gateway URL (**without** `/v1`) and the Token.

---

## 2. Moving to another Mac

The whole design premise of this app is that it can be reinstalled on another
Mac at any time.

### 2.1 Old Mac — export the settings

**一般設定 (General Settings)** → **匯出設定（給另一台 Mac 用）(Export settings for
another Mac)** → save as `.json`.

That file contains **no API keys**. Keys live in the macOS Keychain and are
deliberately never meant to travel between machines.

### 2.2 New Mac — install the app

Use the portable bundle produced in `dist/`:

```
Claude Office Gateway-可攜安裝包-YYYYMMDD.zip
```

Unzip it, double-click **「安裝 Claude Office Gateway.command」**, then launch the
app from **Applications**.

> If macOS reports *「無法驗證開發者」 (cannot be verified)*: this app is ad-hoc
> signed and not notarized by Apple — it is a self-built tool. The install script
> already clears the quarantine flag. If it is still blocked, hold Control and
> click the app → **「打開」→「打開」 (Open → Open)**, or go to
> **系統設定 → 隱私權與安全性 → 「仍要打開」 (Privacy & Security → Open Anyway)**.

### 2.3 New Mac — move the settings over

**一般設定** → **從其他 Mac 搬移設定 (Import settings from another Mac)** → pick
that `.json`. The app first shows a preview (source machine, number of profiles,
what it is about to change) and only applies it after you confirm.

After the import the app behaves as follows:

| Item | Migrates? | Notes |
| --- | --- | --- |
| API profiles (Base URL, model, format) | ✅ Yes | |
| General settings (port, listen mode, origin restrictions, model mapping) | ✅ Yes | |
| HTTPS certificate | 🔄 Regenerated automatically | The certificate's SAN is bound to the LAN IP; the old machine's IP is useless on the new one |
| Certificate trust | ❌ Has to be redone | A new certificate needs a new trust install |
| API keys | ❌ Have to be re-entered | Keychain contents do not cross machines — deliberately |

### 2.4 New Mac — redo the certificate trust

Go to **連線與操作** → **安裝信任（系統金鑰鏈）(Install trust into the system
keychain)** → enter your Mac password. Then restart the gateway and put the new
Gateway URL (the IP has changed) back into the Office add-in.

### 2.5 Old Mac — clean up

**一般設定** → **解除安裝 (Uninstall)** → removes the Keychain item, the
certificate trust and the data folders. Then drag `Claude Office Gateway.app` to
the Trash.

---

## 3. Why HTTPS and a LAN IP are mandatory

This is a measured result, not a guess:

1. The add-in's WebView comes from `https://pivot.claude.ai`, so every request it
   makes is **cross-origin**.
2. **Mixed-content blocking** — a WebView blocks HTTP requests issued from an
   HTTPS page → the gateway must speak **HTTPS**.
3. **Loopback blocking** — the WebView cannot reach `127.0.0.1` → the gateway must
   listen on `0.0.0.0` and be addressed by its **LAN IP**, for example
   `https://192.168.0.54:8443`.
4. **Certificate SAN** — the self-signed certificate's `subjectAltName` must
   contain that LAN IP, otherwise the WebView simply rejects the certificate.
5. **CORS preflight** — MiniMax's endpoint does not list `x-api-key` /
   `anthropic-version` / `anthropic-beta` in `Access-Control-Allow-Headers`, so
   the preflight fails. **This is the main reason the gateway exists**: it adds
   those headers on MiniMax's behalf.

Full evidence: [`docs/01-對話分析.md`](docs/01-對話分析.md) *(Traditional Chinese)*.

---

## 4. Model name mapping

The add-in only understands Claude-family model names (`claude-sonnet-4-6` and
friends), and the official documentation states **Custom model names — Not
configurable in v1**. The mapping therefore has to happen on the gateway side.

**一般設定 → 模型名稱對照 (Model name mapping)** maps the add-in's names onto the
real upstream models. Leaving the *upstream model* field blank makes the gateway
use that profile's Model ID automatically.

`GET /v1/models` publishes only the names the add-in is allowed to see — upstream
model names are never leaked.

---

## 5. Upstream compatibility repairs and error diagnostics

Third-party Anthropic-compatible endpoints (MiniMax being the prime example) are
stricter than Anthropic itself, so requests coming from the add-in are sometimes
rejected wholesale (HTTP 400). The gateway's rule is:

> **Send the request as-is first, and only apply the matching repair — once —
> when the upstream explicitly complains.**

Requests the upstream already accepts are therefore never modified, and there is
no risk of silently rewriting the conversation.

### 5.1 The three structures that get rejected (all confirmed by measurement)

| Request content | Upstream response | What the gateway does |
| --- | --- | --- |
| `thinking.type="disabled"` | 400 requires adaptive thinking | Removes the `thinking` field, then retries |
| Tool missing `input_schema` | 400 function parameters is empty | Adds a minimal `input_schema`, then retries |
| Broken `tool_use` / `tool_result` pairing | 400 tool call result does not follow tool call | Converts the unpairable blocks to text, then retries |

Every MiniMax model (including MiniMax-M4 and MiniMax-M3.1-Flash) enforces
adaptive thinking, so *disable thinking* is always rejected — and the Office
add-in sends *thinking disabled* by default. This is the most common 400.

The repairs delete nothing: unpairable blocks are converted to text so the
information stays in the conversation. **Every adjustment is written to the
diagnostics log — nothing is changed silently.**

Side effect: once `thinking` is removed, the upstream still returns `thinking`
blocks, so the Office add-in may display the reasoning content. That is an
upstream limitation; there is no way to have both.

### 5.2 Error messages now show the real cause

Previously the add-in only said *「請求內容不被上游接受」 (request not accepted by
upstream)* and the user had no idea what to change. Now:

- The add-in's error dialog carries the upstream text, e.g.
  `上游回應 400：請求內容不被上游接受（invalid params, model MiniMax-M4 requires
  adaptive thinking...）`
- The **診斷與日誌 (Diagnostics & Logs)** tab records the raw upstream response,
  the model that was actually used, the duration of each call (`duration_ms`), and
  every compatibility repair that was applied.

### 5.3 Configuration changes take effect immediately

After you save an API profile — or switch the active profile — the running gateway
**restarts itself automatically** and applies the new Base URL / model / timeout.
Without this step the gateway keeps talking to the old upstream, the symptom is
*I changed the model and nothing happened*, the upstream receives the old model
name and answers 400, and it is very hard to notice.

---

## 6. Troubleshooting

1. **Start with the 診斷與日誌 tab.** Every request records its status, its
   duration (`duration_ms`), the model actually used, and the raw upstream
   response. That is where the true reason behind a 400 is.
2. When the add-in says *「請求內容不被上游接受」*, read the error field in the log:
   - Contains `requires adaptive thinking` → the add-in sent *thinking disabled*
     and the upstream refused it. The gateway removes `thinking` and retries
     automatically; if it still fails, look for a second error.
   - Contains `function parameters is empty` or `tool call result does not follow
     tool call` → a tool-calling structure problem; the gateway repairs and retries
     it too.
   - Contains `unknown model` → the model name is wrong. Use **測試連線 (Test
     connection)** to see which models the upstream actually supports.
3. **I changed the model and nothing happened** → check whether the log shows the
   *model X → Y* mapping you set. If it does not, the app is not running or the
   profile was not saved.
4. **Connection error** → check that the HTTPS certificate is trusted, that the
   listen mode is set to **區域網路 (LAN)**, and that the gateway is still running.

---

## 7. Building from source

```sh
# Build for the local architecture only
python3 scripts/build_app.py

# Universal build (Apple Silicon + Intel) and also emit a DMG
python3 scripts/build_app.py --arch both --dmg

# Produce the portable install bundle (zip, with a one-click installer)
sh scripts/make_portable_bundle.sh

# Install into /Applications
sh scripts/install_app.sh
```

`build_app.py` downloads the official prebuilt Python from
`astral-sh/python-build-standalone` and only extracts it **after verifying the
checksum against the official `SHA256SUMS`**.

---

## 8. Running the tests

```sh
python3 -m unittest discover -s tests          # all 201 tests
python3 -m unittest tests.test_acceptance -v   # acceptance tests only
```

Coverage: CORS and preflight, token authentication, IP allow-listing, upstream
forwarding, `anthropic-version` pass-through, model mapping, SSE streaming, OpenAI
format conversion and 501, port conflicts, Keychain CRUD, settings storage and
normalisation, export-without-keys, machine identification, certificate SAN
coverage and regeneration, log redaction, valid/invalid API keys, wrong Base URL,
non-existent model, timeouts, dropped connections, rate limiting, and cleanup
after the app exits (no leftover background process, the port is really released).

It also covers the upstream compatibility repairs: repairs are applied and retried
once **only when the upstream explicitly complains**, requests the upstream accepts
are not modified at all, every repair is written to the log, and the upstream's
raw error text really shows up in the message the add-in sees and in the log.

The acceptance tests start a **real** HTTP server on `127.0.0.1` as the upstream
and talk to it over real TCP, so timeouts, refused connections and mid-stream
disconnects actually happen — they are not simulated return values.

> The `test_keychain` tests need an unlockable login keychain. In a
> non-interactive session they report `OSStatus 100001`
> (`errSecInteractionNotAllowed`); in a normal desktop session they pass.

---

## 9. Security design

- **API keys live only in the macOS Keychain**; the settings file only stores a
  `key_account` reference name.
- **Exported settings never contain keys** (verified by the test suite).
- **The gateway token and the upstream key are different things**: the add-in
  receives the *Gateway Token*. Authentication headers coming from the add-in are
  stripped before forwarding upstream, so the gateway token never leaks to the
  upstream service.
- **Log redaction** — secrets shaped like `Bearer …` or `x-api-key` are masked
  before anything is written to the log; text diagnostic exports are masked too.
- **Only `https://pivot.claude.ai` is allowed by default** as an origin, and it
  can be narrowed further to specific IPs.
- **Uninstall** removes the Keychain item and the certificate trust as well.
- **Logs and exports** — both the text and the JSON diagnostic exports are
  redacted before they leave the app.

Architecture details: [`docs/02-架構與安全.md`](docs/02-架構與安全.md) *(Traditional
Chinese)*. Verified results and the things that are still unverified:
[`docs/03-交付報告.md`](docs/03-交付報告.md) *(Traditional Chinese)*.

---

## 10. Known limitations

- macOS 11 or later only.
- The OpenAI-compatible upstream converter supports **text only**. Images, thinking
  blocks and `tool_use` explicitly return **501** instead of being silently
  degraded.
- The app is ad-hoc signed and not notarized by Apple, so the first launch needs
  the manual *Open Anyway* step described above.
- LAN mode listens on `0.0.0.0`, so it is only suitable on trusted networks such
  as a home or office network.

---

## 11. Repository layout

```
cog/        Application package (gateway, TLS certs, keychain, upstream client,
            compatibility repairs, OpenAI conversion, model mapping, diagnostics,
            settings store, portable bundle handling, Tk UI)
docs/       Detailed documents (Traditional Chinese)
scripts/    Build / install / portable-bundle / UI-preview helpers
tests/      201 unit and acceptance tests
main.py     Entry point for running from source
```

This GitHub repository is the **public copy**. The upstream original lives on a
private Gitea instance (`code.hwyuan.uk`, owner `yhw0213`) and is not reachable
without authentication — anonymous requests to it return 404.
