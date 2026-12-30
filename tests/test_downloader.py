import pytest

from app import analytics, downloader


@pytest.mark.parametrize("url,expected", [
    ("https://www.instagram.com/reel/ABC123/?igsh=xyz", "https://www.instagram.com/reel/ABC123/"),
    ("instagram.com/p/Xy_-9/", "https://www.instagram.com/p/Xy_-9/"),
    ("https://www.instagram.com/reels/ABC123", "https://www.instagram.com/reel/ABC123/"),
    ("https://www.instagram.com/someuser/reel/ABC123/", "https://www.instagram.com/reel/ABC123/"),
    ("  https://m.instagram.com/tv/T1/  ", "https://www.instagram.com/tv/T1/"),
])
def test_normalize_ok(url, expected):
    assert downloader.normalize_url(url) == expected


@pytest.mark.parametrize("url", [
    "https://evil.com/reel/ABC/", "http://169.254.169.254/latest", "https://instagram.com.evil.com/reel/A/",
    "https://www.instagram.com/someuser/", "file:///etc/passwd", "", "https://user@evil.com/reel/A/",
])
def test_normalize_rejects(url):
    with pytest.raises(downloader.DownloadError):
        downloader.normalize_url(url)


class _Boom:
    def __init__(self, msg):
        self.msg = msg

    def __call__(self, opts):
        self.opts = opts
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=True, **kw):
        raise Exception(self.msg)


@pytest.mark.parametrize("raw,expected", [
    ("ERROR: [Instagram] ABC: Unable to download webpage: boom; please report this issue on https://x",
     "Unable to download webpage: boom"),
    ("ERROR: [Instagram] ABC: Requested content is not available, rate-limit reached or login required",
     "Instagram refused the request"),
    ("ERROR: [Instagram] ABC: This content was generated elsewhere", "This content was generated elsewhere"),
])
def test_error_cleanup(monkeypatch, raw, expected):
    boom = _Boom(raw)
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", boom)
    with pytest.raises(downloader.DownloadError) as e:
        downloader.download("instagram.com/reel/ABC", progress=lambda *a: None)
    assert str(e.value).startswith(expected)
    assert boom.opts["allowed_extractors"] == ["Instagram.*"]
    assert "progress_hooks" in boom.opts


def test_posted_at():
    assert downloader._posted_at({"upload_date": "20250131"}) == "2025-01-31"
    assert downloader._posted_at({"upload_date": "2025"}) is None
    assert downloader._posted_at({}) is None


def test_progress_hook():
    calls = []
    h = downloader._progress_hook(lambda *a: calls.append(a))
    h({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100})
    h({"status": "downloading", "downloaded_bytes": 50})  # unknown total: ignored
    h({"status": "finished"})
    assert calls == [("downloading", 0.5), ("processing", 1.0)]


def test_classify_error():
    assert analytics.classify_error("Instagram refused the request (private post, login required...)") \
        == "Instagram blocked / login required"
    assert analytics.classify_error("No video found in that post") == "Post has no video"
    assert analytics.classify_error("Please paste an instagram.com post or reel link.") == "Invalid link"
    assert analytics.classify_error("weird") == "Other"


def test_suggest_category():
    from app import categories
    assert categories.suggest_category("my morning workout", ["gym"]) == "Fitness"
    assert categories.suggest_category("hello", []) == "Other"
    assert categories.extract_hashtags("yum #Food #pasta #food") == ["food", "pasta"]


def test_nice_title():
    from app.categories import nice_title
    assert nice_title("Video by chef", "Best pasta ever 🍝 #food #pasta\nmore") == "Best pasta ever 🍝"
    assert nice_title("Post by chef", "#food #pasta") == "Post by chef"
    assert nice_title("A real title", "caption") == "A real title"
    assert nice_title(None, "made with @blender in 5 min") == "made with @blender in 5 min"
    long = nice_title("Video by a", "word " * 40)
    assert long.endswith("…") and len(long) <= 91


def test_probe_duration(sample_video):
    assert 1.5 < downloader._probe_duration(sample_video) < 2.5


def test_vp9_is_converted_to_h264(tmp_path):
    import subprocess
    src = tmp_path / "video.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=160x284:rate=10", "-t", "1",
                    "-c:v", "libvpx-vp9", "-pix_fmt", "yuv420p", str(src)], check=True)
    assert downloader._codecs(src)["video"] == "vp9"
    out = downloader.ensure_playable(src)
    assert downloader._codecs(out)["video"] == "h264" and not src.exists()


def test_h264_is_left_alone(sample_video, tmp_path):
    import shutil
    p = tmp_path / "video.mp4"
    shutil.copy(sample_video, p)
    assert downloader.ensure_playable(p) == p


def test_format_prefers_h264(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    class Y:
        def __init__(self, opts):
            seen.update(opts)

        def __enter__(self):
            raise Stop

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", Y)
    try:
        downloader.download("instagram.com/reel/A")
    except Exception:
        pass
    assert seen["format"].startswith("bv*[vcodec^=avc1]")
