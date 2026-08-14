# tldv-downloader

Download the video and speaker-labelled transcript of a [tldv.io](https://tldv.io) meeting
you have access to, straight to your own disk.

```
8_2_2026-Meeting.mp4    128 MB, 29m34s, 720p h264 + aac
8_2_2026-Meeting.txt    speaker-labelled transcript
```

Both files are named after the meeting title as tldv reports it.

---

## Requirements

| | |
|---|---|
| Python | 3.8+ |
| [`requests`](https://pypi.org/project/requests/) | `pip install requests` |
| `ffmpeg` | only for video; not needed with `--transcript-only` |

On Debian/Ubuntu:

```bash
sudo apt install ffmpeg python3-requests
```

---

## Credentials

tldv has no public API for this, so both credentials are copied out of your browser's
developer tools. You need a **bearer token** always, and a **playlist URL** for video.

### 1. Bearer token — for metadata and the transcript

1. Log in at <https://tldv.io> and open any meeting
2. DevTools (<kbd>F12</kbd>) → **Network**
3. Click any request to `gw.tldv.io` → **Headers** → **Request Headers**
4. Copy the value of `Authorization`

Paste it with or without the `Bearer ` prefix — the script adds it if missing.

### 2. Playlist URL — for the video

1. In the same meeting, DevTools → **Network**, filter box: `m3u8`
2. Press **play** on the recording
3. Right-click the `playlist.m3u8?t=…` request → **Copy** → **Copy link address**

It looks like `https://puttanesca-v0.tldv.io/v1/playlist.m3u8?t=eyJhbGciOi…`

> **Both expire.** The bearer token is short-lived (typically hours). The playlist token
> lasts **48 hours** — its expiry is the `exp` field inside the JWT. Expect to re-copy
> them; see [Troubleshooting](#troubleshooting).

---

## Usage

```bash
python3 tldv_downloader.py [meeting_url] [--playlist-url URL] [--transcript-only]
```

### Everything (video + transcript)

```bash
TLDV_TOKEN='eyJhbGci…' python3 tldv_downloader.py \
  'https://tldv.io/app/meetings/6a6f647afb7cf600138b555f/' \
  --playlist-url 'https://puttanesca-v0.tldv.io/v1/playlist.m3u8?t=…'
```

### Transcript only — no ffmpeg, no playlist URL

```bash
TLDV_TOKEN='eyJhbGci…' python3 tldv_downloader.py \
  'https://tldv.io/app/meetings/6a6f647afb7cf600138b555f/' --transcript-only
```

### Interactive

Omit the arguments and it prompts. Token input is hidden.

```bash
$ python3 tldv_downloader.py
Enter meeting URL: https://tldv.io/app/meetings/6a6f647afb7cf600138b555f/
Enter Bearer token (input hidden):
```

### Options

| Argument | Meaning |
|---|---|
| `meeting_url` | Meeting URL or bare ID. Query strings and trailing slashes are fine. Prompted if omitted. |
| `--playlist-url` | Playlist URL from DevTools. Without it, video download will almost certainly fail — see [How it works](#how-it-works). |
| `--transcript-only` | Skip the video. Needs neither ffmpeg nor a playlist URL. |
| `TLDV_TOKEN` (env) | Bearer token. Avoids the prompt. |

Prefix the command with a space to keep the token out of your shell history
(requires `HISTCONTROL=ignorespace`).

Existing output files trigger an overwrite prompt, asked once up front — after the title
lookup but before anything is downloaded.

---

## How it works

Three endpoints, only one of which behaves the way you'd expect.

```
GET gw.tldv.io/v1/meetings/<id>/watch-page?noTranscript=true   → title
GET gw.tldv.io/v1/meetings/<id>/transcript                     → transcript
GET puttanesca-v0.tldv.io/v1/playlist.m3u8?t=<JWT>             → video
```

**The transcript** arrives as a flat stream of word objects, each tagged with a speaker.
The script groups *consecutive runs* of the same speaker into turns, preserving
conversation order.

**The video** is the awkward part:

- `video.source` in the metadata response points at `media-files.tldv.io`, but that object
  is unsigned and returns `403` to everybody. It is not usable.
- `/download` returns a presigned mp4 URL pointing at the S3 bucket
  `streaming-source-5ps85qawff1p`, which no longer exists (`NoSuchBucket`). It appears to be
  a retired code path. The script still tries it as a long shot when no `--playlist-url`
  is given.
- What the web player actually uses is `puttanesca-v0.tldv.io`, a signing proxy. The JWT in
  the `t` parameter names the authorised media URL and carries a 48-hour expiry. **No
  cookies or headers are required** — the token alone is the credential.

The playlist that proxy returns is lightly obfuscated. Segment filenames and their
presigned S3 query strings are Caesar-shifted, and the shift is published in a custom
header:

```
#TLDVCONF:170458,12,https://media-files.tldv.io/6ebb29f5…/
           │      │  └─ base URL for segments
           │      └─ Caesar shift, randomised on every response
           └─ expiry
```

Undoing the shift turns `…_000000.on` into `…_000000.ts` and `S-Vhu-Vgbjmdoch` back into
`X-Amz-Algorithm`. The script rewrites the playlist with plain absolute URLs, drops it in a
temp file, and hands it to ffmpeg:

```bash
ffmpeg -protocol_whitelist file,http,https,tcp,tls,crypto -i <tmp>.m3u8 -c copy out.mp4
```

`-c copy` means no re-encoding — it's a remux, so it's network-bound rather than CPU-bound,
and quality is untouched.

---

## Troubleshooting

**`Failed to fetch metadata: HTTP 401 {"message":"Invalid token."}`**
The bearer token expired. Copy a fresh one.

**`Playlist fetch returned HTTP 403 — the token has likely expired`**
The playlist JWT is past its 48-hour window. Copy a fresh playlist URL. To check before
running, decode the `t=` payload — the `exp` field is a Unix timestamp:

```bash
date -d @$(python3 -c "import base64,json,sys;p=sys.argv[1].split('.')[1];print(json.loads(base64.urlsafe_b64decode(p+'='*(-len(p)%4)))['exp'])" '<jwt>')
```

**`NoSuchBucket` / `Direct download failed`**
You ran without `--playlist-url`, so it fell back to the retired `/download` endpoint.
Supply a playlist URL.

**`Unrecognised playlist format`**
The `#TLDVCONF` header is missing or malformed — tldv changed the format, and the decoder
in `deobfuscate_playlist()` needs updating.

**`FFmpeg is not installed or not found in PATH`**
Install ffmpeg, or use `--transcript-only`.

An interrupted video download leaves no partial `.mp4`; downloads are staged through a
`.part` file and only renamed once complete.

---

## Caveats

- **Unofficial.** This is built on undocumented endpoints observed in the web app. Any of
  them can change without notice.
- **Manual credentials.** The API call that mints the playlist JWT hasn't been identified,
  so the playlist URL is a manual copy every 48 hours. This is the main obstacle to
  batching across many meetings.
- **Transcript pagination is unhandled.** If a response carries pagination fields the
  script warns that the transcript may be incomplete, but does not follow further pages.
- Only downloads meetings your own account can already access. It does not bypass any
  access control.
