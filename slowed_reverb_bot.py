import json
import os
import subprocess
import tempfile
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

CHANNELS_FILE = Path("channels.json")
HISTORY_FILE = Path("processed_videos.json")

# 5% slowed (0.95x speed) + 8% deeper voice (0.92x pitch) + wide 3D stage + 30-100% wave + spatial depth + warm EQ
SPEED_FACTOR = 0.95
PITCH_FACTOR = 0.92
MAX_UPLOADS_PER_RUN = 2

CLIENT_PROFILES = [
    None,
    "youtube:player_client=web,mweb",
    "youtube:player_client=android_vr",
    "youtube:player_client=tv_simply",
]

SKIP_KEYWORDS = (
    "teaser",
    "trailer",
    "making",
    "behind the scenes",
    "bts",
    "dialogue",
    "promo",
    "slowed",
    "reverb",
    "lofi",
    "lyrical",
    "jukebox",
    "#shorts",
)


def load_history() -> set[str]:
    if HISTORY_FILE.exists():
        try:
            data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            return set(data.get("video_ids", []))
        except Exception:
            return set()
    return set()


def save_history(video_ids: set[str]) -> None:
    HISTORY_FILE.write_text(
        json.dumps({"video_ids": sorted(video_ids)}, indent=2),
        encoding="utf-8",
    )


def get_youtube_service():
    client_id = os.environ["YT_CLIENT_ID"].strip()
    client_secret = os.environ["YT_CLIENT_SECRET"].strip()
    refresh_token = os.environ["YT_REFRESH_TOKEN"].strip()

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds)


def get_cookies_path() -> str | None:
    cookies_data = os.environ.get("YT_COOKIES", "").strip()
    if not cookies_data:
        return None
    cookies_path = Path("/tmp/yt_cookies.txt")
    cookies_path.write_text(cookies_data, encoding="utf-8")
    return str(cookies_path)


def fetch_latest_videos(channel_url: str, cookies_path: str | None, limit: int = 3) -> list[dict]:
    cmd = [
        "yt-dlp",
        "--flat-playlist",
        "--dump-single-json",
        "--playlist-end",
        str(limit),
    ]
    if cookies_path:
        cmd.extend(["--cookies", cookies_path])
    cmd.append(channel_url)

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        print(f"[WARN] Failed to fetch {channel_url}: {res.stderr.strip()}")
        return []

    try:
        data = json.loads(res.stdout)
        return data.get("entries", [])
    except json.JSONDecodeError:
        return []


def is_valid_song(entry: dict) -> bool:
    title = (entry.get("title") or "").lower()
    duration = entry.get("duration") or 0

    if any(kw in title for kw in SKIP_KEYWORDS):
        return False
    if duration and (duration < 90 or duration > 600):
        return False
    return True


def run_yt_dlp_with_clients(base_args: list[str], video_url: str, cookies_path: str | None) -> subprocess.CompletedProcess:
    profiles = [None, "youtube:player_client=web,mweb"] if cookies_path else CLIENT_PROFILES[1:]
    last_res = None

    for client_arg in profiles:
        cmd = ["yt-dlp", "--remote-components", "ejs:github", *base_args]
        if cookies_path:
            cmd.extend(["--cookies", cookies_path])
        if client_arg:
            cmd.extend(["--extractor-args", client_arg])
        cmd.append(video_url)

        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return res
        last_res = res
        err_line = res.stderr.strip().splitlines()[-1] if res.stderr else "unknown error"
        print(f"[WARN] Client '{client_arg or 'default'}' failed: {err_line}")

    raise RuntimeError(f"yt-dlp failed for all clients. Last error:\n{last_res.stderr if last_res else 'none'}")


def download_video(video_url: str, out_dir: Path, cookies_path: str | None) -> tuple[Path, Path | None, dict]:
    info_res = run_yt_dlp_with_clients(["--dump-json", "--no-playlist"], video_url, cookies_path)
    metadata = json.loads(info_res.stdout)

    out_template = str(out_dir / "original.%(ext)s")
    run_yt_dlp_with_clients(
        [
            "-f",
            "bv*+ba/b",
            "--merge-output-format",
            "mp4",
            "--write-thumbnail",
            "--convert-thumbnails",
            "jpg",
            "--no-playlist",
            "-o",
            out_template,
        ],
        video_url,
        cookies_path,
    )

    video_path = out_dir / "original.mp4"
    if not video_path.exists():
        video_path = next(
            p for p in out_dir.glob("original.*") if p.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}
        )

    thumb_path = out_dir / "original.jpg"
    if not thumb_path.exists():
        thumb_path = None

    return video_path, thumb_path, metadata


def get_sample_rate(input_path: Path) -> int:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=sample_rate",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(input_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    try:
        return int(res.stdout.strip())
    except ValueError:
        return 44100


def apply_audio_video_effect(input_path: Path, output_path: Path) -> None:
    sr = get_sample_rate(input_path)
    pts_factor = 1.0 / SPEED_FACTOR
    tempo_adjust = SPEED_FACTOR / PITCH_FACTOR

    # Video ko exact 5% slow kiya gaya hai taaki audio-video sync rahe
    video_filter = f"setpts={pts_factor:.6f}*PTS"
    # Wide 3D stage + smooth 30-100% L/R wave + stereo layout fix for AAC + subtle room depth + warm EQ
    audio_filter = (
        f"asetrate={sr}*{PITCH_FACTOR},"
        f"aresample={sr},"
        f"atempo={tempo_adjust:.6f},"
        f"aformat=channel_layouts=stereo,"
        f"extrastereo=m=1.4,"
        f"aeval='val(0)*(0.65+0.25*sin(2*PI*0.11*t)+0.10*cos(2*PI*0.065*t))|val(1)*(0.65-0.25*sin(2*PI*0.11*t)+0.10*sin(2*PI*0.083*t))',"
        f"aformat=channel_layouts=stereo,"
        f"aecho=0.88:0.9:45|75:0.14|0.08,"
        f"bass=g=2.5:f=85,"
        f"treble=g=2:f=8000,"
        f"alimiter=limit=0.95"
    )

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(input_path),
        "-vf",
        video_filter,
        "-af",
        audio_filter,
        "-c:v",
        "libx264",
        "-crf",
        "18",
        "-preset",
        "fast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "320k",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    subprocess.run(cmd, check=True)


def sanitize_tags(raw_tags: list[str] | None) -> list[str]:
    if not raw_tags:
        return []
    clean_tags: list[str] = []
    total_chars = 0
    for tag in raw_tags:
        t = str(tag).replace("<", "").replace(">", "").strip()
        if not t:
            continue
        cost = len(t) + (3 if " " in t else 1)
        if total_chars + cost > 460:
            break
        clean_tags.append(t)
        total_chars += cost
    return clean_tags


def upload_to_youtube(youtube, video_path: Path, thumb_path: Path | None, metadata: dict) -> str:
    raw_title = (metadata.get("title") or "New Song").replace("<", "").replace(">", "").strip()
    clean_title = raw_title[:100]

    raw_desc = (metadata.get("description") or "").replace("<", "").replace(">", "").strip()
    clean_desc = raw_desc[:5000]

    clean_tags = sanitize_tags(metadata.get("tags"))

    privacy = os.environ.get("YT_PRIVACY", "public").strip().lower()
    if privacy not in {"public", "unlisted", "private"}:
        privacy = "public"

    snippet = {
        "title": clean_title,
        "description": clean_desc,
        "categoryId": "10",
    }
    if clean_tags:
        snippet["tags"] = clean_tags

    body = {
        "snippet": snippet,
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(str(video_path), chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"Upload progress: {int(status.progress() * 100)}%")

    video_id = response["id"]

    if thumb_path and thumb_path.exists():
        try:
            youtube.thumbnails().set(
                videoId=video_id,
                media_body=MediaFileUpload(str(thumb_path), mimetype="image/jpeg"),
            ).execute()
            print("Original HD thumbnail uploaded successfully!")
        except Exception as exc:
            print(f"[WARN] Thumbnail upload failed (verify channel phone in YouTube Studio if needed): {exc}")

    return video_id


def process_single_url(youtube, video_url: str, cookies_path: str | None) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        print(f"Downloading: {video_url}")
        downloaded, thumb_path, metadata = download_video(video_url, tmp_dir, cookies_path)

        output_mp4 = tmp_dir / "processed.mp4"
        print("Applying 5% slowed + deeper voice + wide 3D 8D wave + warm EQ...")
        apply_audio_video_effect(downloaded, output_mp4)

        print("Uploading to YouTube...")
        uploaded_id = upload_to_youtube(youtube, output_mp4, thumb_path, metadata)
        print(f"Uploaded successfully! Video ID: {uploaded_id}")
        return metadata.get("id", video_url)


def main():
    cookies_path = get_cookies_path()
    youtube = get_youtube_service()
    history = load_history()

    manual_url = os.environ.get("MANUAL_VIDEO_URL", "").strip()
    if manual_url:
        vid_id = process_single_url(youtube, manual_url, cookies_path)
        history.add(vid_id)
        save_history(history)
        return

    if not CHANNELS_FILE.exists():
        raise FileNotFoundError("channels.json not found.")

    channels = json.loads(CHANNELS_FILE.read_text(encoding="utf-8")).get("channels", [])
    uploads_done = 0

    for ch in channels:
        if uploads_done >= MAX_UPLOADS_PER_RUN:
            break

        url = ch["url"]
        print(f"Checking channel: {ch.get('name', url)}")
        entries = fetch_latest_videos(url, cookies_path, limit=3)

        for entry in entries:
            if uploads_done >= MAX_UPLOADS_PER_RUN:
                break

            vid_id = entry.get("id")
            if not vid_id or vid_id in history:
                continue
            if not is_valid_song(entry):
                print(f"Skipping non-song/short: {entry.get('title')}")
                continue

            video_url = f"https://www.youtube.com/watch?v={vid_id}"
            try:
                process_single_url(youtube, video_url, cookies_path)
                history.add(vid_id)
                save_history(history)
                uploads_done += 1
            except Exception as exc:
                print(f"[ERROR] Failed on {video_url}: {exc}")


if __name__ == "__main__":
    main()
