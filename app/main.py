"""Insta Vault: ad-free Instagram video downloader with a private, metadata-only library."""
import logging
import mimetypes
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import admin, db, library, oauth
from .jobs import jobs
from .config import settings

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("insta_vault")

MAX_BODY = 64 * 1024   # API requests are small JSON; anything bigger is refused
STATIC_DIR = Path(__file__).resolve().parent / "static"
mimetypes.add_type("application/manifest+json", ".webmanifest")


@asynccontextmanager
async def lifespan(_app):
    db.init_db()
    jobs.start()
    log.info("Insta Vault started (base_url=%s, providers=%s, dev_login=%s)", settings.base_url,
             [p["id"] for p in oauth.enabled_providers()], settings.dev_login)
    yield
    jobs.stop()


app = FastAPI(title="Insta Vault", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


@app.middleware("http")
async def security(request: Request, call_next):
    # CSRF defence in depth (on top of SameSite=Lax): reject cross-origin writes.
    if request.method in UNSAFE and request.url.path.startswith("/api/"):
        length = request.headers.get("content-length")
        if (length and length.isdigit() and int(length) > MAX_BODY) or request.headers.get("transfer-encoding"):
            return JSONResponse({"detail": "Request too large."}, status_code=413)
        origin = request.headers.get("origin")
        allowed = {settings.origin, f"{request.url.scheme}://{request.url.netloc}"}
        if origin and origin not in allowed:
            return JSONResponse({"detail": "Cross-origin request blocked."}, status_code=403)
    resp = await call_next(request)
    # No third-party anything: this CSP is what keeps the site ad- and tracker-free.
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), interest-cohort=()"
    if settings.secure_cookies:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp


app.include_router(oauth.router)
app.include_router(library.router)
app.include_router(admin.router)


@app.get("/privacy", include_in_schema=False)
def privacy():
    return FileResponse(STATIC_DIR / "privacy.html")


@app.get("/admin", include_in_schema=False)
def admin_page():
    return FileResponse(STATIC_DIR / "admin.html")


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"ok": True}


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
