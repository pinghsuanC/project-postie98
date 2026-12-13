# 📮 Postie98

Send files from my phone to my PC through my own server — with a Windows 98–style [phone app](https://github.com/pinghsuanC/project-postie98-mobile).

<p align="center">
  <img src="docs/screenshots/phone-home.png" alt="Postie98 phone app home screen in a Windows 98 style" width="140">
</p>

<p align="center"><sub>More screenshots in the <a href="https://github.com/pinghsuanC/project-postie98-mobile">Expo repo</a> (pending update).</sub></p>

Devices log in with their own Ed25519 keys (no passwords), pair by scanning a QR code, and transfer files
directly to and from Cloudflare R2 with presigned URLs, so file bytes never pass through the API server.

## Features

- **Passwordless device auth** — each device keeps its private key locally; the server verifies a signed,
  single-use, short-lived challenge and issues a session token (only its hash is stored)
- **Hardware-bound identity** — a keyed (HMAC) fingerprint of the device's hardware IDs is checked at login
- **QR pairing** — the desktop shows a QR with the phone's Cloudflare Access token, then a one-time pairing code
  for the phone to scan
- **Direct-to-storage transfer** — batch uploads and downloads via presigned R2 URLs; uploads are verified in
  storage before they count, downloads are checksum-verified (SHA-256) before the file is deleted from R2
- **Safe downloads** — files land in per-type folders with sanitized, non-clashing names
- **Zero open ports** — the server sits behind a Cloudflare Tunnel and Cloudflare Access (service tokens)

## Architecture

```mermaid
---
config:
  flowchart:
    subGraphTitleMargin:
      top: 8
      bottom: 8
---
flowchart LR
    subgraph OPS["🛠️ Ops"]
        cd["⚙️ GitHub Actions<br/>CI/CD"]
        me["👤 Me<br/>SSH"]
    end

    subgraph DEV["📲 Devices"]
        phone["📱 Phone<br/>Expo"]
        desktop["💻 Desktop<br/>Python"]
    end
    ghcr[("📦 GHCR<br/>image registry<br/>⬇ compose pull")]

    subgraph CF["☁️ Cloudflare<br/>(Tunnel, Zero Trust)"]
        api_app["postie98.pinghsuan.dev<br/>🔐 Access · service tokens"]
        ssh_app["ssh-postie98.pinghsuan.dev<br/>🔐 Access · email OTP / CD token"]
        r2[("🪣 R2 bucket<br/>file bytes")]
    end

    subgraph VM["🖥️ Postie98 · Oracle VM"]
        cfd["cloudflared<br/>(systemd)"]
        subgraph DK["🐳 Docker Compose"]
            api["api container<br/>FastAPI"]
            db[("🗄️ SQLite<br/>./data volume")]
        end
        sshd["sshd<br/>(keys only)"]
    end

    cd -->|push image| ghcr
    cd --> ssh_app
    me --> ssh_app
    phone -->|"API requests"| api_app
    desktop -->|"API requests"| api_app
    ghcr -.-> api
    api_app -. "tunnel → :8000" .- cfd
    ssh_app -. "tunnel → :22" .- cfd
    cfd -->|localhost:22| sshd
    cfd -->|127.0.0.1:8000| api
    api --> db
    phone -->|"PUT · upload<br/>w/ presigned URL"| r2
    desktop -->|"GET · download<br/>w/ presigned URL"| r2
    r2 <-.->|"API checks uploads (HEAD)<br/>and deletes files"| api
```

<sub><i><b>Legend:</b> solid arrows are requests and file transfers, pointing from whoever starts the request ·
dotted lines are the tunnel, deploy-time image pulls, and the API's checks on R2.</i></sub>

How it works, step by step: [**Auth and pairing**](docs/auth.md) · [**File transfer**](docs/file-transfer.md)

File bytes never pass through the API:
1. The phone or desktop asks the API (through Access and the tunnel) for a presigned URL. The API
   signs it locally with the R2 keys (no call to R2) and returns it in the response.
2. The phone uploads with its PUT URL; the desktop downloads with its GET URL — straight to R2.
3. The API talks to R2 itself only to check that an upload landed (HEAD) and to delete files once
   they've been downloaded.

### Request path: Cloudflare Tunnel + Access

- **Cloudflare Tunnel** — `cloudflared` runs on the VM and dials *out* to Cloudflare, so the VM needs no
  inbound firewall rules. Two public hostnames route through it:
  - `postie98.pinghsuan.dev` → `http://127.0.0.1:8000` (the API container)
  - `ssh-postie98.pinghsuan.dev` → `ssh://localhost:22` (admin + deploys)
- **Cloudflare Access** sits in front of both hostnames and rejects anything without valid credentials
  before it reaches the VM:
  - API — each client has its own service token, sent as `CF-Access-Client-Id` / `CF-Access-Client-Secret`
    headers (desktop from its `.env`; the phone scans its token from a QR on the desktop and keeps it in SecureStore).
  - SSH — my email (one-time code) or the CD service token, then a normal SSH key
    (`cloudflared access ssh` as the `ProxyCommand`).
- Access is the outer gate; the API still does its own Ed25519 device auth and session tokens behind it.

### Container: Docker

- `server/Dockerfile` — `python:3.14-slim`, dependencies installed in their own layer, runs as a non-root
  `appuser`, `HEALTHCHECK` against `GET /health`, serves `uvicorn server:app` on port 8000.
- `server/.dockerignore` keeps `.venv`, `.env`, `data/`, tests and caches out of the image.
- `server/docker-compose.yml` (copied to the VM) pulls the image from GHCR, loads `.env`, mounts
  `./data` for the SQLite file, publishes only on `127.0.0.1:8000` (reachable just by `cloudflared`),
  and restarts `unless-stopped`.

### CI/CD: GitHub Actions

`.github/workflows/cicd.yml`:

```
pull request / push to main
  ├─ ruff     ruff check + ruff format --check   (ruff 0.17.4, Python 3.14)
  └─ test     unittest in server/ (HMAC_SECRET is a CI dummy)
        │  push to main only
        ▼
  publish     build server/ → ghcr.io/pinghsuanc/project-postie98:{latest, <sha>}
        ▼
  deploy      (environment: production, one at a time)
              install cloudflared → SSH through Access with the CD service token + deploy key
              → on the VM: docker compose pull && docker compose up -d
              → curl /health through Access (retries 5×)
```

`.github/workflows/auto-merge.yml` turns on squash auto-merge for every new PR, so a PR lands as soon as
`ruff` and `test` pass. Deploy secrets live in the GitHub `production` environment, not in repository secrets.

API contract: `API.md` (not published yet)

## Stack

| Part | Tech |
|---|---|
| Server | Python 3.14, FastAPI, Pydantic, SQLite, `cryptography` (Ed25519) |
| Desktop client | Python (requests, qrcode) |
| Phone | Expo / React Native, Windows 98–inspired UI ([separate repo](https://github.com/pinghsuanC/project-postie98-mobile)) |
| File storage | Cloudflare R2 (S3-compatible, boto3) |
| Hosting | Oracle Cloud VM (Ubuntu), Docker, Cloudflare Tunnel + Access |
| CI/CD | GitHub Actions: Ruff + tests → image to GHCR → deploy through the tunnel |

## Repository layout

```
postie98/
  server/        FastAPI app (routes, repositories, schemas, tests, Dockerfile)
  desktop/       PC client (auth, pairing, downloads)
  .github/       CI/CD workflows
  docs/          auth + file transfer write-ups, screenshots
  API.md         API contract (not published yet)
  Notes.md       local dev notes and troubleshooting
```

## Development

`server/` and `desktop/` each have their own venv, `requirements.txt` and `.env`
(copy the `.env.example` next to it). Setup, running, tests and troubleshooting: [`Notes.md`](Notes.md).

## Roadmap

- [x] **M1** Server skeleton: schema, device registration
- [x] **M2** Auth: challenge → sign → verify → session token; reject replayed and expired challenges
- [x] **M3** Tests for the auth failure cases, in CI
- [x] **M4** Storage: presigned R2 uploads, verified in storage
- [x] **M5** Transfer: presigned downloads, checksum verification, cleanup
- [x] **M6** Phone app: own key in secure storage, register + login, UI design, batch upload
- [x] **M7** Pairing via QR; downloads sorted into per-type folders
- [x] **M8** Deploy: Docker image, Oracle VM, Cloudflare Tunnel + Access, CD from GitHub Actions
- [->] **M9** Gap fixing; Features: unregister (phone + desktop), unpair devices, rename and delete files on the server from mobile
- [] **M10** Features: daily quote, random in-app GIFs (served from R2), properties page, User page
- [ ] **M11** Phone polish: UI updates, end-to-end testing
- [ ] **M12** Project polish: screenshots and a demo GIF of a phone → PC transfer, cleanup, desktop auto-polling at a configurable interval, multithreading upload / download ([details](docs/file-transfer.md#enhancements))

## Ideas for later

Planned fixes and improvements, with details, are in the docs:
- [Auth and pairing → Known gaps](docs/auth.md#known-gaps): open registration, Access JWT check
- [File transfer → Enhancements](docs/file-transfer.md#enhancements): partial-success uploads, parallel
  transfers, cleaning up failed uploads

Other ideas:
- Verify Cloudflare Access JWTs in the API (defense in depth, see [Known gaps](docs/auth.md#known-gaps))
- Restrict `/auth/register` to trusted devices (enrollment code or a device limit, see [Known gaps](docs/auth.md#known-gaps))
- Desktop waits for pairing over a WebSocket instead of polling
- Desktop approval step for new pairings ("Pixel 8 wants to pair — accept?")
- iOS support through a web client (ASP.NET Core)
- Phone: file previews, renaming before upload, "Share to Postie98"
- Local AI agent to rename and sort received files
- A nicer desktop UI (progress bars, a window instead of the terminal)
- ESP32 e-ink status display
- 2FA
- Hardware-backed device keys (Windows TPM, Android Keystore / iOS Secure Enclave), so private keys can't be
  copied off the device; needs ECDSA P-256 instead of Ed25519
- Split dev-only packages (ruff, coverage, …) into `requirements-dev.txt` to slim down the production image