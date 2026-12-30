"""Instagram download via yt-dlp into a throwaway temp dir.

The video file is only kept long enough to stream it to the user once;
the caller is responsible for deleting `workdir` afterwards.
"""
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

from .categories import nice_title
from .config import settings

ALLOWED_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com", "instagr.am", "www.instagr.am"}
_PATH_RE = re.compile(r"^/(?:[\w.]+/)?(reel|reels|p|tv)/([A-Za-z0-9_-]+)")
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
THUMB_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


class DownloadError(Exception):
    pass


@dataclass
class DownloadResult:
    source_url: str
    workdir: Path
    video_path: Path
    thumb_path: Path | None
    title: str
    uploader: str
    caption: str
    duration: float | None
    posted_at: str | None = None
    uploader_name: str = ""
    extra: dict = field(default_factory=dict)


def normalize_url(url: str) -> str:
    """Validate that this is an Instagram post/reel URL and return a canonical form.

    Restricting hosts here also stops yt-dlp being used to fetch arbitrary URLs (SSRF).
    """
    url = (url or "").strip()
    if not re.match(r"^https?://", url):
        url = "https://" + url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise DownloadError("Please paste an instagram.com post or reel link.")
    m = _PATH_RE.match(parsed.path)
    if not m:
        raise DownloadError("That link doesn't look like an Instagram post, reel or IGTV video.")
    kind, code = m.groups()
    kind = "reel" if kind == "reels" else kind
    return f"https://www.instagram.com/{kind}/{code}/"


def _make_thumb(src: Path | None, video: Path, dest: Path) -> Path | None:
    """Produce a small JPEG thumbnail; fall back to grabbing a frame from the video."""
    inputs = []
    if src:
        inputs.append(["-i", str(src)])
    inputs.append(["-ss", "1", "-i", str(video)])
    for inp in inputs:
        cmd = ["ffmpeg", "-y", "-loglevel", "error", *inp, "-frames:v", "1",
               "-vf", "scale=360:-2", "-q:v", "4", str(dest)]
        try:
            subprocess.run(cmd, check=True, timeout=30, capture_output=True)
            if dest.exists() and dest.stat().st_size > 0:
                return dest
        except (subprocess.SubprocessError, FileNotFoundError):
            continue
    return None


def _progress_hook(cb):
    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                cb("downloading", min(d.get("downloaded_bytes", 0) / total, 1.0))
        elif d.get("status") == "finished":
            cb("processing", 1.0)
    return hook


def _has_video(entry: dict) -> bool:
    return any(f.get("vcodec") != "none" for f in entry.get("formats") or [])


def _clean_error(e: Exception) -> str:
    msg = re.sub(r"^ERROR:\s*(\[\w+\]\s*[\w-]+:\s*)?", "", str(e)).split("; please report")[0]
    if re.search(r"\blogin\b|rate[- ]?limit", msg, re.I):
        return ("Instagram refused the request (private post, login required, or rate limit). "
                "Try again later.")
    if re.search(r"no video formats|requested format is not available", msg, re.I):
        return "No video found in that post (it may be a photo)."
    if re.search(r"larger than max-filesize|file is larger", msg, re.I):
        return f"That video is larger than the {settings.max_video_mb} MB limit."
    return msg


def download(url: str, progress=None) -> DownloadResult:
    """Download one Instagram video. `progress(stage, fraction)` is called from yt-dlp's thread.

    Carousels: the first item that actually has video is used (photos are skipped).
    """
    source_url = normalize_url(url)
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="job-", dir=settings.tmp_dir))
    cap = settings.max_video_height
    opts = {
        "outtmpl": str(workdir / "video.%(ext)s"),
        # Prefer H.264 + AAC: VP9/AV1 inside .mp4 won't play in QuickTime, Photos or on iPhone.
        "format": (f"bv*[vcodec^=avc1][height<={cap}]+ba[acodec^=mp4a]/b[vcodec^=avc1][height<={cap}]/"
                   f"bv*[vcodec^=avc1]+ba/bv*[height<={cap}]+ba/b[height<={cap}]/bv*+ba/b"),
        "merge_output_format": "mp4",
        "max_filesize": settings.max_video_mb * 1024 * 1024,
        "writethumbnail": True,
        "allowed_extractors": ["Instagram.*"],
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 20,
    }
    if settings.ig_cookies_file:
        # yt-dlp rewrites the cookie file on exit; give each job its own copy so parallel jobs can't corrupt it.
        local = workdir / "cookies.txt"
        try:
            shutil.copyfile(settings.ig_cookies_file, local)
            opts["cookiefile"] = str(local)
        except OSError:
            pass
    if progress:
        opts["progress_hooks"] = [_progress_hook(progress)]
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(source_url, download=False, process=False)
            if info.get("_type") == "playlist" or "entries" in info:
                entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
                target = next((e for e in entries if _has_video(e)), None)
                if target is None:
                    raise DownloadError("No video found in that post (it may be photos only).")
                inherit = {k: info[k] for k in ("webpage_url", "original_url", "extractor", "extractor_key",
                                                  "webpage_url_basename", "webpage_url_domain") if k in info}
                target = {**inherit, **target}
                target.pop("_type", None)
            else:
                target = info
            info = ydl.process_ie_result(target, download=True)
    except DownloadError:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except Exception as e:  # yt-dlp raises many types
        shutil.rmtree(workdir, ignore_errors=True)
        raise DownloadError(_clean_error(e)) from e

    files = list(workdir.iterdir())
    video = next((f for f in files if f.suffix.lower() in VIDEO_EXTS), None)
    if not video:
        shutil.rmtree(workdir, ignore_errors=True)
        raise DownloadError("No video found in that post (it may be a photo).")
    if progress:
        progress("processing", 1.0)
    try:
        video = ensure_playable(video)
    except DownloadError:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    raw_thumb = next((f for f in files if f.suffix.lower() in THUMB_EXTS), None)
    thumb = _make_thumb(raw_thumb, video, workdir / "thumb_small.jpg")

    caption = info.get("description") or ""
    handle = info.get("channel") or ""          # Instagram username
    full_name = info.get("uploader") or ""      # display name
    return DownloadResult(
        source_url=source_url,
        workdir=workdir,
        video_path=video,
        thumb_path=thumb,
        title=nice_title(info.get("title"), caption),
        uploader=handle or full_name,
        uploader_name=full_name if full_name != handle else "",
        caption=caption,
        duration=info.get("duration") or _probe_duration(video),
        posted_at=_posted_at(info),
    )


PLAYABLE_VIDEO = {"h264", "hevc"}
PLAYABLE_AUDIO = {"aac", "mp3", "alac"}


def _codecs(video: Path) -> dict[str, str]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "csv=p=0",
                          str(video)], capture_output=True, text=True, timeout=20, check=True).stdout
    found: dict[str, str] = {}
    for line in out.splitlines():
        name, _, kind = line.partition(",")
        found.setdefault(kind.strip(), name.strip())
    return found


def ensure_playable(video: Path) -> Path:
    """Re-encode to H.264/AAC MP4 when the source codec won't play on Apple devices (e.g. VP9, AV1, Opus)."""
    try:
        codecs = _codecs(video)
    except (subprocess.SubprocessError, FileNotFoundError):
        return video
    v_ok = codecs.get("video") in PLAYABLE_VIDEO
    a_ok = "audio" not in codecs or codecs.get("audio") in PLAYABLE_AUDIO
    if v_ok and a_ok and video.suffix.lower() == ".mp4":
        return video
    out = video.with_name("video-playable.mp4")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video),
           *(["-c:v", "copy"] if v_ok else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p"]),
           *(["-c:a", "copy"] if a_ok else ["-c:a", "aac", "-b:a", "128k"]),
           "-movflags", "+faststart", str(out)]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=900)
    except (subprocess.SubprocessError, FileNotFoundError) as e:
        raise DownloadError("Couldn't convert this video to a format your device can play.") from e
    video.unlink(missing_ok=True)
    return out


def _probe_duration(video: Path) -> float | None:
    """Instagram often omits duration; read it from the file."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                              "default=noprint_wrappers=1:nokey=1", str(video)],
                             capture_output=True, text=True, timeout=20, check=True).stdout.strip()
        return round(float(out), 2) if out else None
    except (subprocess.SubprocessError, FileNotFoundError, ValueError):
        return None


def _posted_at(info: dict) -> str | None:
    d = info.get("upload_date")  # YYYYMMDD
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if d and len(d) == 8 and d.isdigit() else None
