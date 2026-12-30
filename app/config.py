"""Settings from environment variables, with an optional `.env` file (never overrides real env)."""
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if value[:1] in ('"', "'"):
            value = value[1:].split(value[0], 1)[0]
        else:
            value = value.split(" #", 1)[0].strip()   # allow trailing comments
        os.environ.setdefault(key.strip(), value)


_load_dotenv(ROOT / ".env")


def _bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    base_url: str
    data_dir: Path
    dev_login: bool
    download_workers: int
    rate_limit_per_hour: int
    ig_cookies_file: str | None
    facebook_graph_version: str
    admin_accounts: frozenset[str]
    max_video_mb: int
    max_video_height: int
    min_free_mb: int
    max_queued_per_user: int
    max_queue: int

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def is_local(self) -> bool:
        return (urlparse(self.base_url).hostname or "") in LOCAL_HOSTS

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def origin(self) -> str:
        p = urlparse(self.base_url)
        return f"{p.scheme}://{p.netloc}"

    def provider_creds(self, provider: str) -> tuple[str, str] | None:
        key = provider.upper()
        cid, secret = os.environ.get(f"{key}_CLIENT_ID"), os.environ.get(f"{key}_CLIENT_SECRET")
        return (cid, secret) if cid and secret else None


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "testserver"}


def load() -> Settings:
    base_url = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
    dev_login = _bool("DEV_LOGIN")
    if dev_login and (urlparse(base_url).hostname or "") not in LOCAL_HOSTS:
        # Never let a shared, admin-capable dev account exist on a public deployment.
        import logging
        logging.getLogger("insta_vault").warning("DEV_LOGIN ignored because BASE_URL is not localhost")
        dev_login = False
    return Settings(
        base_url=base_url,
        data_dir=Path(os.environ.get("INSTA_VAULT_DATA", ROOT / "data")),
        dev_login=dev_login,
        download_workers=int(os.environ.get("DOWNLOAD_WORKERS", "2")),
        rate_limit_per_hour=int(os.environ.get("RATE_LIMIT_PER_HOUR", "60")),
        ig_cookies_file=os.environ.get("IG_COOKIES_FILE") or None,
        facebook_graph_version=os.environ.get("FACEBOOK_GRAPH_VERSION", "v21.0"),
        # Permanent provider IDs (shown on /admin when you're not an admin), e.g. "google:1234,x:5678".
        # A verified Google email also works: "google:me@gmail.com".
        admin_accounts=frozenset(a.strip().lower() for a in os.environ.get("ADMIN_ACCOUNTS", "").split(",")
                                 if ":" in a),
        max_video_mb=int(os.environ.get("MAX_VIDEO_MB", "500")),
        max_video_height=int(os.environ.get("MAX_VIDEO_HEIGHT", "1080")),
        min_free_mb=int(os.environ.get("MIN_FREE_MB", "2048")),
        max_queued_per_user=int(os.environ.get("MAX_QUEUED_PER_USER", "10")),
        max_queue=int(os.environ.get("MAX_QUEUE", "200")),
    )


settings = load()
