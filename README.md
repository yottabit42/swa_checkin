# Southwest Auto Check-In Web App

A hardened, self-hosted web application for automated Southwest Airlines check-in, exposed exclusively through a **Cloudflare Tunnel** (`https://swa.example.com`) with **zero open host ports**.

## Screenshots

### Multi-Trip Dashboard (Masked PNRs & Live NTP Countdown)
![SWA Auto Check-In Dashboard](docs/images/dashboard.png)

### Master Password Login & Zero-PII Browser Push Notification
| Master Password Login | Zero-PII Web Push Notification |
| :---: | :---: |
| ![Master Password Login](docs/images/login.png) | ![Zero-PII Browser Push Notification](docs/images/push-notification.png) |

## Features

- **Persistent Multi-Trip Scheduler:** Manage multiple upcoming trips and passengers concurrently; armed trips survive container restarts automatically.
- **Exact-Time Check-In Engine:** Pre-loads stealth headless Chromium tabs (Playwright) ahead of time, synchronizes with NTP servers (`time.google.com`, `pool.ntp.org`, `time.cloudflare.com`), clicks Check In at exact time $T$, and retries every `0.5s` (or immediately if latency exceeds `0.5s`). Also supports a direct HTTP engine (`curl_cffi`).
- **Real-Time Dashboard (SSE):** Live countdown timers, phase transitions, boarding position results, NTP sync status, and an instant **8-second Dry-Run** simulator.
- **Zero-PII Web Push & PWA:** Installable Progressive Web App with browser/mobile push notifications that never include confirmation numbers or passenger names.

## Security Architecture

- **Encrypted at Rest (AES-256-GCM):** All confirmation numbers (PNRs), passenger names, boarding passes, VAPID private keys, and push subscriptions are encrypted in SQLite (`WAL` + `secure_delete=ON`, mode `0600`) using Argon2id key derivation and per-row/column AAD. A wrong `DATA_ENCRYPTION_PASSWORD` fails fast on startup.
- **Strong Authentication & Session Hardening:** Argon2id password verification, SHA-256 hashed session tokens in SQLite, `HttpOnly` + `SameSite=Strict` + `Secure` (`__Host-swa_session`) cookies, progressive brute-force lockout (`429`), CSRF + `Origin` protection, and one-click **Log Out All Devices**.
- **Strict Browser Hardening:** Strict Content-Security-Policy (`script-src 'self'; style-src 'self'`, zero inline scripts/styles, zero external CDNs), `HSTS`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`, and disabled public OpenAPI/Swagger endpoints.
- **Privacy & Auto-Purge:** PNRs and names are masked by default (click-to-reveal auto-hides after 15s), logs pass through a PII/secret redaction filter, debug screenshots are disabled by default (when enabled, saved encrypted as `.enc` and purged after 24h), and completed trips auto-purge after `RETENTION_DAYS` (default `7`).
- **Hardened Container Stack:** Non-root `appuser` (UID `10001`), read-only root filesystems (`read_only: true`), `cap_drop: [ALL]`, `no-new-privileges:true`, memory/PID limits, isolated Docker `internal_net`, and `cloudflared` sidecar with no published host ports.

---

## First-Time Setup

### 1. Generate Application Secrets

Create or update `.env` (automatically written with `chmod 0600`) with an Argon2id login password hash (`APP_PASSWORD_HASH`) and a high-entropy database encryption key (`DATA_ENCRYPTION_PASSWORD`):

```bash
.venv/bin/python scripts/init_secrets.py
```

For non-interactive automation, pass the login password via an environment variable:

```bash
SWA_LOGIN_PASS='your-strong-password' .venv/bin/python scripts/init_secrets.py \
  --password-env SWA_LOGIN_PASS --non-interactive
```

> **Important:** Back up `DATA_ENCRYPTION_PASSWORD` securely. Changing it without re-initializing `/data` will prevent the app from decrypting existing database records.

### 2. Provision Cloudflare Tunnel & DNS

Export a Cloudflare API token with **Account → Cloudflare Tunnel: Edit** and **Zone → DNS: Edit** (plus **Zone: Read**) permissions, then run the idempotent provisioning script:

```bash
export CLOUDFLARE_API_TOKEN="your-cloudflare-api-token"
.venv/bin/python scripts/setup_cloudflare.py
```

This script:
1. Locates the `example.com` zone and account.
2. Creates or reuses the remote-managed Cloudflare Tunnel named `swa`.
3. Configures remote ingress: `swa.example.com -> http://app:8000` with a `http_status:404` catch-all.
4. Creates or updates the proxied `CNAME` record `swa.example.com -> <tunnel-id>.cfargotunnel.com`.
5. Fetches the tunnel token and writes `CLOUDFLARE_TUNNEL_TOKEN` into `.env` (`chmod 0600`) without printing any secret values.

### 3. Review `.env` and Start the Stack

Compare `.env` against [`.env.example`](.env.example) to confirm `PUBLIC_ORIGIN`, `VAPID_SUBJECT`, `RETENTION_DAYS`, and `COOKIE_SECURE=true`, then build and start both services:

```bash
docker compose up -d --build
```

Verify container health:

```bash
docker compose ps
docker compose logs -f app cloudflared
```

Once `swa-checkin-app` reports `healthy`, `swa-checkin-cloudflared` automatically connects and serves the app at `https://swa.example.com`.

### Local Development (Without Docker)

For local HTTP testing only, set `COOKIE_SECURE=false`, `DATA_DIR=./data`, and `PUBLIC_ORIGIN=http://127.0.0.1:8000` in `.env`, then run:

```bash
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

---

## Web Push Notifications Setup

VAPID keys are generated automatically on first startup and stored encrypted in SQLite—no manual VAPID key configuration is needed (only set `VAPID_SUBJECT=mailto:you@example.com` in `.env`).

1. Open `https://swa.example.com` and log in.
2. Click **Enable Notifications** in the top bar and grant browser permission.
3. Click **Test** to verify delivery (push notifications contain only the trip label, status, and boarding group/position—never confirmation numbers or passenger names).
4. **iOS / iPadOS:** Safari requires installing the site as a Home Screen PWA first (**Share → Add to Home Screen**), then opening the installed app and tapping **Enable Notifications**.

---

## Optional: Cloudflare Access (Zero Trust)

For an extra authentication layer at Cloudflare's edge in front of the app's own login:

1. In the Cloudflare Zero Trust dashboard, create a **Self-Hosted Application** for `swa.example.com` and attach an Allow policy (e.g., your email address or identity provider).
2. Copy your **Team Domain** (e.g., `myteam.cloudflareaccess.com`) and the application's **Application Audience (AUD) Tag**.
3. Add both to `.env`:
   ```env
   CF_ACCESS_TEAM_DOMAIN=myteam.cloudflareaccess.com
   CF_ACCESS_AUD=your-application-audience-tag
   ```
4. Recreate the app container:
   ```bash
   docker compose up -d app
   ```

When configured, the app verifies the RS256 `Cf-Access-Jwt-Assertion` header against Cloudflare's JWKS on every route except `/api/health`.

---

## Troubleshooting

- **App refuses to start with encryption/sentinel error:** `DATA_ENCRYPTION_PASSWORD` does not match the key used to create `/data/swa.db`. Restore the original passphrase in `.env`, or remove the old database volume (`docker compose down -v`) if you intend to start fresh.
- **`429 Too Many Requests` on login:** Progressive brute-force lockout triggered after repeated wrong passwords (5 fails → 5 min, 10 fails → 30 min, 20 fails → 24 hr). Wait for the `Retry-After` window to expire.
- **Cloudflare Tunnel shows 502/503:** Confirm `swa-checkin-app` is healthy (`docker compose ps`) and inspect `docker compose logs cloudflared`. Re-run `scripts/setup_cloudflare.py` if the tunnel token was rotated.
- **CSRF `403` errors behind proxy:** Verify `PUBLIC_ORIGIN` in `.env` exactly matches the URL in your browser (scheme + hostname, e.g. `https://swa.example.com`).
- **Encrypted debug screenshots:** Keep `ALLOW_DEBUG_SCREENSHOTS=false` for normal operation. If troubleshooting a Southwest UI change, temporarily enable debug screenshots in Settings (or `.env`); captures are stored encrypted under `/data/screenshots/*.enc`, downloadable only while authenticated, and auto-purged after 24 hours.
- **Logs:** View redacted application logs in the dashboard **Settings & Logs** drawer or via `docker compose logs --tail=100 app`.
