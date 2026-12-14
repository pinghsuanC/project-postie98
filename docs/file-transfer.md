# File transfer

How a file gets from the phone to the PC. Written from `server/files/routes.py`,
`server/storage/object_storage.py` and the desktop's `desktop/app/apis/file_apis.py`.
Both devices are already logged in (see [auth.md](auth.md)); every API call below carries the session
token and goes through Cloudflare Access.

**The one rule:** file bytes never pass through the API. The API only hands out short-lived
**presigned URLs** for Cloudflare R2 and keeps track of each file's status. The devices move the bytes
straight to and from R2.

## Upload (phone)

```mermaid
sequenceDiagram
    participant P as Phone
    participant API as Postie98 API
    participant R2 as Cloudflare R2

    Note over P: pick up to 20 files,<br/>compute each SHA-256 (natively, 64 KB reads)
    P->>API: POST /files/prepare-batch-upload<br/>receiver_id + name, size, type, checksum per file
    API->>API: receiver is my active paired device?<br/>(else 404, nothing created)
    API->>API: create a "pending" row per file,<br/>object key = receiver_id/file_id
    API->>API: sign a PUT URL per file (valid 1 h)
    API-->>P: file_id + upload_url per file
    loop each file, one at a time
        P->>R2: PUT the whole file to upload_url<br/>(one request, streamed natively, no chunking)
        R2-->>P: 200
    end
    P->>API: POST /files/finish-batch-upload<br/>(file_ids whose PUT worked)
    API->>R2: HEAD each object
    R2-->>API: exists, size
    API->>API: every file present with the declared size?<br/>then mark all "uploaded"
    API-->>P: file_ids
```

- Both `prepare-batch-upload` and `prepare-upload` only accept the sender's **active paired device**
  as `receiver_id`. An unknown, revoked or unpaired receiver gets `404` and no rows or URLs are created.
- Signing a URL is local math with the R2 secret key; it doesn't call R2. The API only talks to R2
  itself for the **HEAD** check and, later, the delete.
- `finish-batch-upload` is all-or-nothing for the IDs it's given: if any file is missing in R2 or the
  wrong size, it fails (`409`) and **none** of them is marked uploaded, so the phone can retry.
  (Partial success is planned, see [Enhancements](#enhancements).)

## Download (desktop)

The desktop checks for files when it starts (auto-polling is on the roadmap).

```mermaid
sequenceDiagram
    participant PC as Desktop
    participant API as Postie98 API
    participant R2 as Cloudflare R2

    PC->>API: GET /files/check-pending-download
    API-->>PC: files with status "uploaded" for this device
    PC->>API: GET /files/prepare-download
    API->>API: sign a GET URL per file (valid 1 h, max 50 files)
    API-->>PC: name, size, checksum, download_url per file
    loop each file
        PC->>R2: GET download_url
        R2-->>PC: file bytes, streamed in 1 MiB chunks into name.part
        PC->>PC: SHA-256 matches the uploader's checksum?<br/>yes: rename .part to the final name<br/>no: delete .part, retry next run
    end
    PC->>API: POST /files/finish-download (ids that passed)
    API->>API: mark them "downloaded"
    API->>R2: delete the objects
    API->>API: mark the deleted ones "deleted"
    API-->>PC: finished ids, and any that failed to delete
```

- Files land in the download folder (`DOWNLOAD_DIR`, default `~/Downloads/postie98`), sorted into
  per-type subfolders. Names are sanitized, and a clash becomes `name-1.ext`, `name-2.ext`, …
- The download goes to a `.part` file first, so a half-finished download never looks like a real file.
- The desktop never sends its Cloudflare Access token to R2: requests to presigned URLs use plain
  `requests`, and the API session only adds the headers for the API's own host.

## File status flow in SQLite

```mermaid
stateDiagram-v2
    [*] --> pending: INSERT row<br/>(prepare-batch-upload)
    pending --> uploaded: finish-batch-upload<br/>(HEAD check passed)
    uploaded --> downloaded: finish-download<br/>(desktop checksum passed)
    downloaded --> deleted: object deleted from R2
    deleted --> [*]
```

`downloaded` without `deleted` means the file reached the PC but the R2 delete failed; the object is
still in the bucket.

## What this guarantees

| Concern | How it's handled |
|---|---|
| Server bandwidth / memory | Bytes go straight between the devices and R2 |
| Leaked URLs | Presigned URLs expire after 1 hour and work for one object only |
| A phone claiming an upload that never happened | `finish-batch-upload` checks each object exists in R2 with the declared size |
| Corrupted or tampered downloads | The desktop compares SHA-256 with the checksum the phone sent, before keeping the file |
| Sending to a device you're not paired with | `prepare-batch-upload` / `prepare-upload` only accept the sender's active paired device (`404` otherwise) |
| Another device downloading your files | Download routes only return files whose `receiver_id` is the caller |
| Files piling up in R2 | Objects are deleted once the desktop confirms a good download (failed sends can leave some; see [Enhancements](#enhancements)) |
| Overwriting files on the PC | Sanitized names, no overwrites (`-1`, `-2` suffixes) |
| Renaming someone else's file, or into a path | `rename-file` only lets the file's sender or receiver rename it (`403` otherwise), only while `pending`/`uploaded`; the new name may only hold letters, digits, spaces, `-` and `_`, and the original extension is kept (lower-cased) |

## Known gaps

- The upload check compares **size only**; the checksum is verified on the desktop, not the server.
- A presigned PUT URL doesn't pin the size or content type, so within the hour it could be used to
  upload different bytes. The desktop's checksum check catches that on download.
- Files stuck in `pending` (prepared but never finished) and objects whose delete failed aren't cleaned
  up automatically yet (see [Enhancements](#enhancements)).

## Enhancements

- **Partial success for `finish-batch-upload`.** Files are independent, so one bad file shouldn't hold
  back the rest. Planned behaviour:

  | Situation | Status | Result |
  |---|---|---|
  | All files OK | `200` | all marked `uploaded` |
  | Some missing or wrong size | `200` | good ones marked `uploaded`; `failed` lists the rest with a reason |
  | None OK | `409` | nothing changes (as now) |
  | Unknown or not-pending ID | `404` | nothing changes (as now) |

  Failed files stay `pending` and the phone retries only those. This changes the response the phone
  relies on (a partly failed batch is `200` instead of `409`), so it ships together with a phone update
  that reads `failed`, plus an `API.md` update.

- **Parallel downloads on the desktop.** Files download one at a time today. Downloads are network
  I/O, so a small thread pool (e.g. `ThreadPoolExecutor`, 3–4 workers) helps despite Python's GIL:
  each worker streams and checks one file, and `finish-download` still runs once at the end with the
  ids that passed. No server change needed.

- **Parallel uploads on the phone.** The phone PUTs one file at a time today. JavaScript is
  single-threaded, but the uploads themselves run natively (`expo-file-system`), so starting 2–3
  PUTs at once is possible without threads. It mostly helps batches of small files; one large
  file is limited by the phone's upload bandwidth either way. Lives in the mobile repo
  ("parallel PUTs" in its Not done list). No server change needed.

- **Cleaning up failed uploads.** R2 stores a PUT only once the whole body arrives, so a failed
  upload never leaves half a file, and the desktop only sees `uploaded` files. But failures leave
  leftovers nothing removes yet:

  | Fails when | Left behind |
  |---|---|
  | The PUT breaks off (offline, stalled) | a `pending` row (no object in R2) |
  | The PUT reaches R2 but the phone never sees the `200` | a `pending` row **and** an object in R2 |
  | All PUTs work but `finish-batch-upload` fails | `pending` rows **and** objects for the whole send |

  The phone's Retry sends those files again under new `file_id`s, so the old rows and objects are
  orphaned. Fixes, cheapest first:
  - An R2 **lifecycle rule** (bucket settings, no code) deleting objects older than e.g. 7 days.
  - A periodic server cleanup: delete `pending` rows older than the URL lifetime, and their objects.
  - `POST /files/cancel` (🚧 planned) so the phone cleans up its own failed send right away.
  - Partial success for `finish-batch-upload` (above) shrinks the third case.
