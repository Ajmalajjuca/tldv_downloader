import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from getpass import getpass
from urllib.parse import urlparse

import requests

API_BASE = "https://gw.tldv.io/v1/meetings"
# tldv serves HLS through a signing proxy. Segment names and their presigned S3
# query strings are Caesar-shifted; the shift is published in a #TLDVCONF line as
# "<expiry>,<shift>,<base_url>" and is randomised per response.
TLDVCONF = "#TLDVCONF:"
REQUEST_TIMEOUT = 30
# (connect, read) — generous read timeout, since this streams a multi-GB body.
DOWNLOAD_TIMEOUT = (30, 120)
CHUNK_SIZE = 1 << 20
MAX_FILENAME_BYTES = 200

# Keys that would indicate the transcript endpoint returned only one page.
PAGINATION_KEYS = ("page", "pages", "nextPage", "next", "cursor", "hasMore", "total", "totalCount")


def extract_meeting_id(url):
    """Pull the meeting id out of a tldv URL, ignoring query strings and fragments."""
    parsed = urlparse(url)
    segments = [s for s in parsed.path.split("/") if s]
    if not segments:
        return None
    meeting_id = segments[-1]
    if meeting_id in ("app", "meetings"):  # trailing path word, not an id
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]+", meeting_id):
        return None
    return meeting_id


def sanitize_filename(name, fallback):
    """Make a server-supplied name safe to use as a filename on any platform."""
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    # A leading dash would be read as a flag by ffmpeg and most other tools.
    name = name.lstrip("-").strip(". \t")
    name = name.encode("utf-8")[:MAX_FILENAME_BYTES].decode("utf-8", "ignore").strip(". ")
    return name or fallback


def get_json(url, headers, what):
    """GET a URL and return parsed JSON, exiting with a readable message on failure."""
    try:
        res = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        print(f"Failed to fetch {what}: {exc}")
        sys.exit(1)

    if res.status_code != 200:
        print(f"Failed to fetch {what}: HTTP {res.status_code}")
        print(res.text)
        sys.exit(1)

    try:
        return res.json()
    except ValueError:
        print(f"Failed to parse {what} response as JSON")
        print(res.text)
        sys.exit(1)


def join_words(words):
    """Join transcript tokens, without inserting a space before trailing punctuation."""
    out = ""
    for word in words:
        if not word:
            continue
        if out and word[0] not in ".,!?;:%)]}" and not word.startswith(("'", "’")):
            out += " "
        out += word
    return out


def build_transcript(flat):
    """Group words into consecutive speaker turns, preserving chronological order."""
    segments = []
    for item in flat:
        if not isinstance(item, dict):
            continue
        speaker = item.get("speaker") or "Unknown"
        word = item.get("word", "")
        if segments and segments[-1][0] == speaker:
            segments[-1][1].append(word)
        else:
            segments.append((speaker, [word]))

    return "\n\n".join(f"{speaker}: {join_words(words)}" for speaker, words in segments)


def fetch_download_url(meeting_id, headers):
    """Ask the API to mint a presigned mp4 URL. Returns None if unavailable.

    The signature expires in roughly 12 minutes, so call this immediately before
    downloading and never persist the result.
    """
    try:
        res = requests.get(f"{API_BASE}/{meeting_id}/download", headers=headers, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        print(f"Could not reach the download endpoint: {exc}")
        return None
    if res.status_code != 200:
        print(f"Download endpoint returned HTTP {res.status_code}")
        return None
    try:
        payload = res.json()
    except ValueError:
        return None
    return payload.get("url") if isinstance(payload, dict) else None


def download_file(url, dest):
    """Stream a presigned URL to disk with progress. Returns True on success.

    No Authorization header is sent: the signature lives in the query string, and
    S3 rejects requests that present two auth mechanisms at once.
    """
    part = dest + ".part"
    try:
        with requests.get(url, stream=True, timeout=DOWNLOAD_TIMEOUT) as res:
            if res.status_code != 200:
                print(f"Download failed: HTTP {res.status_code}")
                print(res.text[:300])
                return False

            total = int(res.headers.get("Content-Length") or 0)
            done = 0
            with open(part, "wb") as f:
                for chunk in res.iter_content(CHUNK_SIZE):
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        pct = done * 100 // total
                        print(f"\r  {done / 1e6:.1f} / {total / 1e6:.1f} MB ({pct}%)", end="", flush=True)
                    else:
                        print(f"\r  {done / 1e6:.1f} MB", end="", flush=True)
            print()

            if total and done != total:
                print(f"Incomplete download: got {done} of {total} bytes.")
                os.remove(part)
                return False
    except requests.RequestException as exc:
        print(f"\nDownload failed: {exc}")
        if os.path.exists(part):
            os.remove(part)
        return False

    os.replace(part, dest)
    return True


def caesar(text, shift):
    """Rotate ASCII letters by `shift`, leaving everything else alone."""
    out = []
    for c in text:
        if "a" <= c <= "z":
            out.append(chr((ord(c) - 97 + shift) % 26 + 97))
        elif "A" <= c <= "Z":
            out.append(chr((ord(c) - 65 + shift) % 26 + 65))
        else:
            out.append(c)
    return "".join(out)


def deobfuscate_playlist(text):
    """Turn a proxied playlist into one with plain absolute segment URLs.

    Returns None if the #TLDVCONF header is missing or malformed, which would mean
    tldv changed the format.
    """
    lines = text.splitlines()
    conf = next((l for l in lines if l.startswith(TLDVCONF)), None)
    if conf is None:
        # Not obfuscated (or a plain master playlist) — hand it to ffmpeg as-is.
        return text if "#EXTM3U" in text else None

    try:
        _expiry, shift_s, base = conf[len(TLDVCONF):].split(",", 2)
        shift = int(shift_s)
    except ValueError:
        return None

    out = []
    for line in lines:
        if line.startswith(TLDVCONF):
            continue
        if not line or line.startswith("#"):
            out.append(line)
        else:
            out.append(base + caesar(line, shift))
    return "\n".join(out) + "\n"


def download_hls(playlist_url, dest, overwrite_flag):
    """Fetch the proxied playlist, decode it, and let ffmpeg remux to mp4."""
    if shutil.which("ffmpeg") is None:
        print("FFmpeg is not installed or not found in PATH; it is required for HLS.")
        return False

    try:
        res = requests.get(playlist_url, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        print(f"Could not fetch the playlist: {exc}")
        return False
    if res.status_code != 200:
        print(f"Playlist fetch returned HTTP {res.status_code} — the token has likely expired.")
        return False

    playlist = deobfuscate_playlist(res.text)
    if not playlist:
        print("Unrecognised playlist format; tldv may have changed how it serves media.")
        return False

    segments = sum(1 for l in playlist.splitlines() if l and not l.startswith("#"))
    print(f"Playlist decoded: {segments} segments. Remuxing…")

    # ffmpeg needs the playlist on disk to accept absolute https segment URLs.
    tmp = tempfile.NamedTemporaryFile("w", suffix=".m3u8", delete=False, encoding="utf-8")
    try:
        tmp.write(playlist)
        tmp.close()
        cmd = [
            "ffmpeg", "-hide_banner", overwrite_flag,
            "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
            "-i", tmp.name, "-c", "copy", dest,
        ]
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as exc:
        print("FFmpeg failed with exit code", exc.returncode)
        return False
    finally:
        os.unlink(tmp.name)
    return True


def confirm_overwrite(paths):
    """Ask before clobbering existing output files. Returns the ffmpeg overwrite flag."""
    existing = [p for p in paths if os.path.exists(p)]
    if not existing:
        return "-n"
    print("\nThese files already exist:")
    for path in existing:
        print(f"  {path}")
    if input("Overwrite? [y/N]: ").strip().lower() not in ("y", "yes"):
        print("Aborted.")
        sys.exit(1)
    return "-y"


def main():
    parser = argparse.ArgumentParser(description="Download a tldv meeting's video and transcript.")
    parser.add_argument("meeting_url", nargs="?", help="https://tldv.io/app/meetings/<id>/")
    parser.add_argument(
        "--playlist-url",
        help="A puttanesca playlist.m3u8?t=… URL copied from DevTools. Valid ~48h.",
    )
    parser.add_argument("--transcript-only", action="store_true", help="Skip the video entirely.")
    args = parser.parse_args()

    meeting_url = args.meeting_url or input("Enter meeting URL: ").strip()

    auth_token = os.environ.get("TLDV_TOKEN", "").strip()
    if not auth_token:
        auth_token = getpass("Enter Bearer token (input hidden): ").strip()
    if not auth_token:
        print("No token provided.")
        sys.exit(1)
    if not auth_token.startswith("Bearer "):
        auth_token = "Bearer " + auth_token

    meeting_id = extract_meeting_id(meeting_url)
    if not meeting_id:
        print("Invalid meeting URL. Expected something like https://tldv.io/app/meetings/<meeting_id>/")
        sys.exit(1)

    headers = {"Authorization": auth_token}

    # ---------------------------
    # METADATA (video source + name)
    # ---------------------------
    print("\nFetching metadata...")
    meta = get_json(f"{API_BASE}/{meeting_id}/watch-page?noTranscript=true", headers, "metadata")

    if not isinstance(meta, dict):
        print("Metadata response format is unexpected:")
        print(json.dumps(meta, indent=2)[:2000])
        sys.exit(1)

    video = meta.get("video") or {}
    meeting = meta.get("meeting") or {}
    name = meeting.get("name") or video.get("title") or meeting_id

    name = sanitize_filename(str(name), meeting_id)
    video_filename = f"{name}.mp4"
    transcript_filename = f"{name}.txt"

    outputs = [transcript_filename] if args.transcript_only else [transcript_filename, video_filename]
    overwrite_flag = confirm_overwrite(outputs)

    # ---------------------------
    # TRANSCRIPT (before the video, so a failure here costs nothing)
    # ---------------------------
    print("\nDownloading transcript…")
    t_json = get_json(f"{API_BASE}/{meeting_id}/transcript", headers, "transcript")

    if not isinstance(t_json, dict):
        print("Transcript response format is unexpected:")
        print(json.dumps(t_json, indent=2)[:2000])
        sys.exit(1)

    raw_data = t_json.get("data", [])
    if not isinstance(raw_data, list):
        print("Transcript response format is unexpected:")
        print(json.dumps(t_json, indent=2)[:2000])
        sys.exit(1)

    flat = []
    for arr in raw_data:
        if isinstance(arr, list):
            flat.extend(arr)

    if not flat:
        print("No transcript data found in the response.")
        sys.exit(1)

    paging = {k: t_json[k] for k in PAGINATION_KEYS if k in t_json}
    if paging:
        print(f"Warning: transcript response carries pagination fields {paging}.")
        print("Only the first page was saved — the transcript may be incomplete.")

    with open(transcript_filename, "w", encoding="utf-8") as f:
        f.write(build_transcript(flat))
    print(f"Transcript saved as: {transcript_filename}")

    if args.transcript_only:
        print("\nDONE ✔")
        return

    # ---------------------------
    # VIDEO
    # ---------------------------
    # Two routes, neither documented by tldv:
    #   1. --playlist-url: the signing proxy the web player uses. Reliable, but the
    #      token has to be copied from DevTools and lasts ~48h.
    #   2. /download: returns a presigned mp4, but currently points at a retired
    #      bucket, so treat it as a long shot rather than the primary path.
    # `video.source` from watch-page is an unsigned S3 object and always 403s.
    ok = False
    if args.playlist_url:
        ok = download_hls(args.playlist_url, video_filename, overwrite_flag)
    else:
        print("\nRequesting a download URL…")
        signed_url = fetch_download_url(meeting_id, headers)
        if signed_url:
            print("Downloading video…")
            ok = download_file(signed_url, video_filename)
            if not ok:
                print("Direct download failed (see the error above).")

    if not ok:
        print("\nCould not download the video. The transcript was still saved.")
        if not args.playlist_url:
            print(
                "\nTo fetch the video, grab a playlist token from your browser:\n"
                "  1. Open the meeting, DevTools -> Network, filter: m3u8\n"
                "  2. Press play, then copy the request URL of playlist.m3u8?t=…\n"
                f"  3. Re-run:  python3 {os.path.basename(__file__)} '{meeting_url}' \\\n"
                "                  --playlist-url '<paste>'"
            )
        sys.exit(1)

    print(f"Video saved as: {video_filename}")
    print("\nDONE ✔")


if __name__ == "__main__":
    main()
