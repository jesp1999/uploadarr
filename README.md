# Uploadarr

LAN/VPN-only upload portal for a home media server. Users upload video, audio, audiobooks and books; every
file is validated as it arrives. An admin reviews each upload, edits the suggested metadata and files it into
the matching library.

## Access

Authelia forward-auth through your reverse proxy supplies `Remote-User` and `Remote-Groups`; the app has no login of its own.
`users` upload and see their own uploads. `admins` also review, file, reject and undo. Headers are trusted only
from `TRUSTED_PROXIES`. `/healthz` and `/stats` need no login (add an Authelia bypass for `^/healthz$`).

## Validation

Accepted extensions: video `.mp4 .mkv .webm .mov .avi .m4v`; audio `.mp3 .flac .m4a .m4b .ogg .opus .wav .aac`;
books `.epub .pdf .cbz .mobi .azw3`. Audio and video must pass `ffprobe`, agree with their extension, and decode
cleanly at the start and end. EPUB, CBZ, PDF and MOBI get structure checks. A failing file is refused with a
reason and is never queued. Uploads are refused above `MAX_UPLOAD_BYTES` (20 GiB) or when free space would drop
under `MIN_FREE_BYTES` (100 GiB).

## Layouts

All under `/media`, one mount. Filing hardlinks into the library, then removes the staged copy.

| Type | Path |
|---|---|
| Show | `Uploads_Shows/Show (Year)/Season 01/Show - S01E01 - Title.ext`, plus `tvshow.nfo`, `poster.jpg` |
| Movie | `Uploads_Movies/Title (Year)/Title (Year).ext`, plus NFO and `poster.jpg` |
| Video | `Uploads_Videos/<Folder>/Name/Name.ext`, plus NFO and `poster.jpg` |
| Music | `Uploads_Music/Artist/Album (Year)/[NN - ]Title.ext`, copied with the chosen tags written; an existing folder for the same album is reused whatever its year |
| Audiobook | `Uploads_Audiobooks/Author/Title/Title.ext`, plus `metadata.json` and `cover.jpg` |
| Book | `Uploads_Books/Author/Title/Title.ext`, plus `cover.jpg` when a cover could be extracted |
| Album (zip) | `Uploads_Music/Artist/Album (Year)/NN - Title.ext`, multi-disc `.../Album (Year)/CD 01/NN - Title.ext`, plus `cover.jpg` |

`MUSIC_NAMING=lidarr` switches music filenames to Lidarr's default style, `Artist - Album - NN - Title Quality.ext`
(for example `Band - LP - 04 - Song MP3-320.mp3`). It is off by default because it repeats the artist and album that
the folders already say, which leaves less room for the title in the 255-byte filename limit; long names are still
shortened so a filing never fails on length.

Add each `Uploads_*` folder as an extra folder in the matching Jellyfin, Audiobookshelf or Kavita library. Never
add them to Sonarr, Radarr or Lidarr. NFOs carry only what the admin confirmed and end with `<lockdata>true</lockdata>`.
Undo links the file back into staging, removes what the filing created, and returns the item to the queue.

## Problems report

Every accepted upload gets a list of problems, worked out once at upload time and stored with it. Nothing here
blocks an upload. The uploader sees the list straight after sending, on the upload page and later under My uploads;
the admin sees it on the review card and in the new-upload Discord alert. Warnings are probably worth fixing; notes are
worth knowing.

| Upload | What is checked |
|---|---|
| Music | missing title, artist or album tag; no track number or year; no embedded cover; garbled tag text (wrong encoding); placeholder title such as `Track 01`; invalid track or year; under 10 s; lossy under 112 kbps |
| Audiobook (`.m4b`) | no title or author; no chapters; no cover; garbled tags |
| Video | no audio track; no preview image; under 360 px high; under 5 s |
| Book | no cover (EPUB, CBZ, PDF); no title or author (EPUB, PDF); a title left over from a tool (`Microsoft Word - doc1.docx`) or a placeholder; garbled text |
| Album zip | missing album artist or title; no cover; tracks without numbers, numbered twice, or gaps in a disc's numbering; garbled or placeholder tags; skipped files; no year; mixed formats; tracks with no title tag; very short or low-bitrate tracks |

The checks and their thresholds are in `build/uploadarr/problems.py`. A bug in a check is caught and ignored, so it
can never cost anyone an upload.

## Covers and upload errors

Book covers are best effort and never block an upload: EPUB (the declared cover image, else an image named like a
cover), CBZ (the first page in natural order) and PDF (page 1, rendered by poppler's `pdftoppm`). MOBI and AZW3 have
none. The cover is shown on the review card, filed as `cover.jpg`, and used in the Discord alert.

The upload page calls `/session` before sending each file. A browser whose Authelia login has expired is redirected
to the portal, which the page recognises, so it says "your sign-in has expired" before a large file is sent. After
an upload it explains the failure in plain words: the app's own reason (for example "not a valid media file"), or,
when a proxy or the network answered, whether the connection dropped, the file was too big, the server is
restarting, or access was denied.

## Zip uploads (albums)

Trusted accounts (Authelia group `trusted`, which must also be in `users`; admins always) can upload one `.zip`
holding one music album. Everyone else is told zips are limited to trusted accounts, before the file is read.

**Accepted layouts** (all are tolerated on the way in and rewritten to the output layout above, with tags as the
source of truth, then folder names, then filenames):

| Source | What is understood |
|---|---|
| Jellyfin | `Artist/Album/01 - Title.ext`, `cover.jpg`/`folder.jpg`/`front.jpg` |
| iTunes | `Artist/Album/1-01 Title.m4a` (disc-track), `Compilations/Album` (gives Various Artists), `Unknown Artist/Unknown Album` (left blank), art in the tags |
| Windows Media Player | `Artist/Album/01 Title.wma`, `AlbumArt_{GUID}_Large.jpg` (the `Small` files are ignored), `desktop.ini` ignored |
| Lidarr | `Album (Year)/Artist - Album - 01 - Title FLAC.flac`, `CD 01` / `Vinyl 01` / `Digital Media 01` folders |

**Checks at upload:** the zip must open; at most `MAX_ZIP_ENTRIES` entries and `MAX_ZIP_UNPACKED_BYTES` unpacked
(declared, and re-counted as bytes are written); no unsafe paths (`..`, absolute, drive letters, NUL), symbolic
links, encrypted entries or nested archives; no two entries with the same name (case-insensitive); an entry over
50 MiB that compresses more than 200:1 is refused. Only audio (`.mp3 .flac .m4a .ogg .opus .wav .aac .wma`) and
images (`.jpg .jpeg .png .webp`) are extracted; everything else is skipped and listed to the admin, and junk
(`Thumbs.db`, `desktop.ini`, `.DS_Store`, `._*`, iTunes `.itl`/`.xml`, `__MACOSX`) is ignored. `.m4p` (iTunes DRM)
is refused. Every track passes the same `ffprobe` and head/tail decode checks as a single file, the chosen cover
must be a readable image, one bad file rejects the whole zip and names it. A zip may hold one album or a whole artist folder
(`Artist/Album/tracks`): each album folder becomes its own queue item, reviewed and filed separately. Two
different albums mixed in the same folder are refused. Extraction is our own code, never `unzip`.

**What cannot be checked:**
- A malicious payload inside an audio container or image. `ffprobe` and `ffmpeg` do parse them, so a decoder bug
  is a real risk; keeping `ffmpeg` current and the container unprivileged (read-only root, no capabilities) limits it.
- A track that decodes at both ends but is damaged in the middle (only the first and last seconds are decoded).
- Mislabelled content, copyright or provenance: tags and folder names are taken at face value.
- A zip bomb that stays under the caps (the caps are the defence, so keep them realistic).
- A trusted account misusing its access. The `trusted` group is the control; the app does not rate-limit it.
- Whether an image is appropriate, or whether the album matches what the uploader says it is.

## Discord alerts

All optional and sent off the request thread, so a Discord outage never fails or delays an upload or a filing.
A new upload posts `New upload from <user>: <file> (<size>, looks like <type>)`. Filing posts an embed per upload
(`Movie Added: Title (Year)`, `Episode Added: Show S01E02 - Title`, one `Episodes Added: Show (N)` for a batch,
`Music Added`, `Audiobook Added`, `Book Added`, `Video Added`) with the uploader, library and poster. The stale-queue
ping fires when any upload has waited longer than `QUEUE_PING_DAYS`.

## Settings

Create `uploadarr.env` beside the Compose file with mode 640. Do not quote values. `DRY_RUN` defaults to on.

| Variable | Default | Purpose |
|---|---|---|
| `TRUSTED_PROXIES` | none | CIDRs allowed to send identity headers, e.g. your reverse proxy's `/32` (required unless `AUTH_DISABLED=1`) |
| `DRY_RUN` | `1` | `0` allows writes |
| `MAX_UPLOAD_BYTES`, `MIN_FREE_BYTES` | 20 GiB, 100 GiB | Upload size cap and free-space floor |
| `MUSIC_NAMING` | `short` | `short` is `NN - Title`; `lidarr` is `Artist - Album - NN - Title Quality` |
| `DISCORD_WEBHOOK_URL` | empty | New-upload alert and the stale-queue ping. Empty turns both off |
| `DISCORD_ADDED_WEBHOOK_URL` | empty | Seerr-style alert when an upload is filed. Use a different webhook; it never falls back to the one above |
| `QUEUE_PING_DAYS` | `7` | Age that triggers the stale-queue ping, sent at most once every 24 hours |
| `ADMIN_GROUP`, `USER_GROUP`, `TRUSTED_GROUP` | `admins`, `users`, `trusted` | Authelia group names; `trusted` (plus `users`) may upload zips, admins always may |
| `MAX_ZIP_ENTRIES`, `MAX_ZIP_UNPACKED_BYTES` | 500, 10 GiB | Zip limits |
| `AUTH_DISABLED`, `DEV_USER` | off, `dev` | Development only: everyone is an admin |
| `STAGING_DIR`, `SHOWS_DIR`, `MOVIES_DIR`, `VIDEOS_DIR`, `MUSIC_DIR`, `BOOKS_DIR`, `AUDIOBOOKS_DIR`, `DB_PATH` | see compose | Paths (set in Compose, not the env file) |

## Tests

```bash
uv venv /tmp/uploadarr-venv
uv pip install --python /tmp/uploadarr-venv/bin/python -r build/requirements.txt pytest
/tmp/uploadarr-venv/bin/python -m pytest
```
Needs `ffmpeg` and `ffprobe` on the path.

## Deployment

1. Create a media directory holding `Uploads_{Staging,Shows,Movies,Videos,Music,Books,Audiobooks}`, and a data
   directory, both writable by the container user (`1000:1000` by default).
2. Compose defaults to `./media` and `./data`. To change paths, user, time zone or the container's address, add a
   `docker-compose.override.yml` (ignored by git).
3. Create the `proxy-net` Docker network if you do not have it, and attach your reverse proxy to it. Create
   `uploadarr.env` with `TRUSTED_PROXIES` and `DRY_RUN=1`, then run `docker compose up -d --build`.
4. Proxy a host to `uploadarr:8000` with `client_max_body_size 0` and Authelia forward-auth. Authelia rule:
   `two_factor` for `group:users`; bypass `^/healthz$`; review paths limited to `group:admins` as defence in depth.
5. Add the `Uploads_*` folders to Jellyfin, Audiobookshelf and Kavita. Check previews, set `DRY_RUN=0`, recreate.
6. Back up `uploadarr.sqlite3` from the data directory.

## Not yet built

Bulk "file as a show", zips for anything but music, multi-album zips, and covers for MOBI and AZW3 books.


## Disk usage widget

The admin queue page starts with the space uploads really take on the server: queued items (zips counted after
unpacking) plus what has been filed, per uploader. Space is measured in allocated blocks and hard links count once.

## Previewing media

Each queue card has a player for video, audio and every album track (admins only, served from staging with Range support so seeking works). The browser plays the file itself, so formats it cannot decode (for example some `.wma`, `.mkv` or `.avi` files) show an error even though the file is valid.
