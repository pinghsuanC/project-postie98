# Auth and pairing

How a device proves who it is, and how a phone and a PC get linked. Written from the server code
(`server/auth/`, `server/pairing/`) and the desktop client (`desktop/app/auth/`, `desktop/app/desktop_client.py`).

There are two separate gates in front of every request:

1. **Cloudflare Access**: is this one of *my* clients at all? (a service token, checked at Cloudflare's edge)
2. **Device auth**: which device is this, and is it really that device? (Ed25519 keys, checked by the API)

This page is about the second gate, plus pairing. Request/response shapes live in `API.md` (not published yet).

## Registration (once per device)

Each device creates its own **Ed25519 key pair** the first time it runs. The private key never leaves
the device: the desktop keeps it in `device_key.pem` (gitignored), the phone in SecureStore.

```mermaid
sequenceDiagram
    participant D as Device
    participant API as Postie98 API
    participant DB as SQLite

    Note over D: first run: generate Ed25519 key pair,<br/>collect hardware IDs
    D->>API: POST /auth/register<br/>public key, fingerprint, name, platform
    API->>API: check it's a valid Ed25519 key,<br/>HMAC the fingerprint with HMAC_SECRET
    API->>DB: store public key + HMAC'd fingerprint
    API-->>D: device_id
    Note over D: save device_id locally
```

- **Fingerprint:** the desktop hashes its motherboard UUID, CPU ID, board serial and first disk serial
  (SHA-256); the phone hashes its Android ID (SHA-256). The server stores only an **HMAC** of that value, keyed with `HMAC_SECRET`, so a leaked
  database doesn't reveal it, and can't be matched against without the secret.
- A public key can only be registered once (`409` otherwise).

## Login (challenge–response)

No passwords: the device proves it holds the private key by signing a random challenge.

```mermaid
sequenceDiagram
    participant D as Device
    participant API as Postie98 API
    participant DB as SQLite

    D->>API: POST /auth/challenge (device_id)
    API->>DB: delete this device's old challenges,<br/>store a new random one (expires in 60 s)
    API-->>D: challenge (32 random bytes)
    Note over D: sign the challenge<br/>with the private key
    D->>API: POST /auth/verify-challenge<br/>device_id, challenge, signature, fingerprint
    API->>DB: load device (must exist and be active)
    API->>API: HMAC(fingerprint) matches the stored one?
    API->>DB: fetch AND delete the challenge (single use)
    API->>API: challenge belongs to this device, not expired,<br/>signature valid for the stored public key?
    API->>DB: mark expired sessions revoked,<br/>store SHA-256(session token), expires in 24 h
    API-->>D: session token
    Note over D: send as "Authorization: Bearer token"<br/>on every later request
```

Every protected route hashes the bearer token, looks up an **active, unexpired** session with that hash,
then checks the device is still **active** (`401` for an unknown or expired session, `403` for a revoked
device). A session lasts a fixed **24 hours** from login; after that the client logs in again
(challenge → verify), which needs only its key and fingerprint, no user input.

## Pairing (phone ↔ PC)

Pairing links exactly two devices. The desktop drives it, in two QR steps:

1. **Config QR**: carries the phone's own Cloudflare Access service token, straight from the desktop's
   `.env`. It never goes through the server, is shown for 15 seconds, then the terminal is cleared.
   This way the token isn't baked into the app.
2. **Pairing QR**: carries a one-time pairing code.

```mermaid
sequenceDiagram
    participant PC as Desktop
    participant API as Postie98 API
    participant P as Phone

    Note over PC,P: both are registered and logged in
    PC->>P: config QR (phone's Access token, 15 s)
    PC->>API: POST /pairing-request/start
    API->>API: random code, store only its SHA-256,<br/>expires in 180 s
    API-->>PC: pairing_request_id, code, expires_at
    PC->>P: pairing QR (the code)
    loop every 2 s until accepted or expired
        PC->>API: GET /pairing-request/{id}/get
        API-->>PC: status
    end
    P->>API: POST /pairing-request/claim (code)
    API->>API: code matches a pending, unexpired request<br/>from ANOTHER device?<br/>neither device already paired?
    API->>API: mark request accepted + create the pair<br/>(one transaction, so a code can't be claimed twice)
    API-->>P: paired_with: desktop's name and platform
    API-->>PC: status accepted (on the next poll)
```

- Starting a new pairing deletes the desktop's earlier pending requests.
- Pairs are **1-to-1**: a device that is already paired gets `409` until it unpairs.

## Unregister

A device can remove itself with `POST /auth/unregister`. It is refused while any file it sent or
receives is still waiting (`pending` or `uploaded`), so nothing is left half-delivered. This block is
deliberate: the device stays registered until every one of its files is `downloaded` (or `deleted`).

```mermaid
sequenceDiagram
    participant D as Device
    participant API as Postie98 API
    participant DB as SQLite

    D->>API: POST /auth/unregister (Bearer token)
    API->>DB: session active? device active?
    API->>DB: BEGIN IMMEDIATE (write lock)
    API->>DB: any file to/from it still pending or uploaded?
    alt yes
        API-->>D: 409, nothing changed
    else no
        API->>DB: device → revoked, fingerprint + public key → NULL<br/>sessions → revoked, pairs → revoked<br/>pending pairing requests → rejected, challenges deleted
        API-->>D: device_id
        Note over D: forget device_id and token
    end
```

- The device row stays (files still point at it), but the HMAC'd fingerprint and the public key are
  wiped, so the server keeps nothing that identifies the hardware or the key.
- Because the key is gone from the database, the same key can register again later as a new device.
- Desktop (no UI yet): `python main.py --unregister` asks you to type `unregister`, then calls the endpoint.
  Only after a 200 does it delete `device.json` and `device_key.pem`; on 409 it keeps both so you can retry.

## What this protects against

| Threat | Protection |
|---|---|
| Random internet traffic | Cloudflare Access rejects anything without a service token before it reaches the VM |
| Password leaks / guessing | There are no passwords; only a signature from the device's private key logs in |
| Replaying a captured login | Challenges are single-use (deleted when read) and expire after 60 s |
| A leaked session token | It stops working 24 h after login: the lookup only accepts sessions whose `expires_at` is still ahead |
| Using one device's challenge for another | The challenge is tied to the device that asked for it |
| A copied private key on other hardware | The login also needs the hardware fingerprint, so a leaked key file alone isn't enough (malware on the PC could read both) |
| Stolen database | Only SHA-256 hashes of session tokens and pairing codes, and HMACs of fingerprints, are stored |
| Someone else claiming a pairing code | The code is random, expires in 180 s, is shown only on the PC's screen, and can be claimed once |
| Access token baked into the phone app | It's handed over by QR from the PC instead |
| A removed device keeping access | Unregister revokes its sessions and pairs in the same transaction as the device, so its old token stops working at once |
| Identifying data left after a device is removed | Unregister sets the fingerprint HMAC and public key to `NULL` |
| An upload slipping in while a device unregisters | The file check and the revoke run under one write lock (`BEGIN IMMEDIATE`) |

## Known gaps

- **`/auth/register` is open** to anyone who gets past Cloudflare Access (see "Ideas for later" in the README).
- The API doesn't verify the Cloudflare Access JWT itself yet; it trusts that Access sits in front.
