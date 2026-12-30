"""Sign in with Google, Facebook or X (OAuth 2.0 authorization-code flow, PKCE where supported).

Each provider is enabled only when <PROVIDER>_CLIENT_ID and <PROVIDER>_CLIENT_SECRET are set.
Redirect URI to register with each provider:  {BASE_URL}/auth/{provider}/callback
"""
import base64
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import analytics, auth, db
from .config import settings

STATE_COOKIE = "iv_oauth"
STATE_TTL = 600
MAX_AVATAR_BYTES = 2_000_000

router = APIRouter()
log = logging.getLogger("insta_vault.oauth")


def http_client() -> httpx.Client:
    """Overridden in tests with an httpx.MockTransport."""
    return httpx.Client(timeout=10, follow_redirects=True)


class OAuthError(Exception):
    """`code` is what the browser sees (mapped to fixed text in the UI); the message is for logs only."""

    def __init__(self, message: str, code: str = "failed"):
        super().__init__(message)
        self.code = code


@dataclass
class Profile:
    subject: str
    display_name: str
    handle: str | None = None
    email: str | None = None
    avatar_url: str | None = None


@dataclass
class Provider:
    name: str
    label: str
    authorize_url: str
    scope: str
    pkce: bool
    exchange: Callable[[httpx.Client, str, str, str, tuple[str, str]], str]
    profile: Callable[[httpx.Client, str], Profile]
    extra_params: dict | None = None


def _json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400:
        err = data.get("error_description") or data.get("error") or resp.text[:200]
        if isinstance(err, dict):
            err = err.get("message", str(err))
        raise OAuthError(f"Provider returned {resp.status_code}: {err}")
    return data


# ---------- Google (OpenID Connect) ----------
def _google_exchange(http, code, verifier, redirect_uri, creds):
    data = _json(http.post("https://oauth2.googleapis.com/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
        "client_id": creds[0], "client_secret": creds[1], "code_verifier": verifier,
    }))
    return data["access_token"]


def _google_profile(http, token):
    d = _json(http.get("https://openidconnect.googleapis.com/v1/userinfo",
                       headers={"Authorization": f"Bearer {token}"}))
    return Profile(subject=str(d["sub"]), display_name=d.get("name") or d.get("email") or "Google user",
                   email=d.get("email") if d.get("email_verified") else None, avatar_url=d.get("picture"))


# ---------- Facebook ----------
def _fb(path: str) -> str:
    return f"https://graph.facebook.com/{settings.facebook_graph_version}/{path}"


def _facebook_exchange(http, code, verifier, redirect_uri, creds):
    data = _json(http.get(_fb("oauth/access_token"), params={
        "client_id": creds[0], "client_secret": creds[1], "redirect_uri": redirect_uri, "code": code,
    }))
    return data["access_token"]


def _facebook_profile(http, token):
    d = _json(http.get(_fb("me"), params={"fields": "id,name,email,picture.width(256).height(256)",
                                         "access_token": token}))
    pic = ((d.get("picture") or {}).get("data") or {})
    return Profile(subject=str(d["id"]), display_name=d.get("name") or "Facebook user", email=d.get("email"),
                   avatar_url=None if pic.get("is_silhouette") else pic.get("url"))


# ---------- X (Twitter) OAuth 2.0 ----------
def _x_exchange(http, code, verifier, redirect_uri, creds):
    data = _json(http.post("https://api.x.com/2/oauth2/token", auth=creds, data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
        "code_verifier": verifier, "client_id": creds[0],
    }))
    return data["access_token"]


def _x_profile(http, token):
    d = _json(http.get("https://api.x.com/2/users/me", params={"user.fields": "profile_image_url"},
                       headers={"Authorization": f"Bearer {token}"}))["data"]
    avatar = (d.get("profile_image_url") or "").replace("_normal.", "_400x400.") or None
    return Profile(subject=str(d["id"]), display_name=d.get("name") or d.get("username") or "X user",
                   handle=d.get("username"), avatar_url=avatar)


PROVIDERS: dict[str, Provider] = {
    "google": Provider("google", "Google", "https://accounts.google.com/o/oauth2/v2/auth",
                       "openid email profile", True, _google_exchange, _google_profile,
                       {"prompt": "select_account"}),
    "facebook": Provider("facebook", "Facebook", "https://www.facebook.com/{v}/dialog/oauth",
                         "public_profile,email", False, _facebook_exchange, _facebook_profile),
    "x": Provider("x", "X", "https://x.com/i/oauth2/authorize",
                  "users.read tweet.read", True, _x_exchange, _x_profile),
}


def enabled_providers() -> list[dict]:
    out = [{"id": p.name, "label": p.label} for p in PROVIDERS.values() if settings.provider_creds(p.name)]
    if settings.dev_login:
        out.append({"id": "dev", "label": "Dev user (local only)"})
    return out


def _redirect_uri(provider: str) -> str:
    return f"{settings.base_url}/auth/{provider}/callback"


def _back(params: dict) -> RedirectResponse:
    resp = RedirectResponse("/?" + urlencode(params) if params else "/", status_code=303)
    resp.delete_cookie(STATE_COOKIE, path="/auth")
    return resp


# ---------- avatars (stored locally so the UI never loads third-party images) ----------
def _sniff_image(data: bytes) -> bool:
    return data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or data[:4] == b"GIF8" \
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")


def _store_avatar(http: httpx.Client, user_id: int, url: str | None) -> None:
    if not url or not url.startswith("https://"):
        return
    try:
        r = http.get(url)
        if r.status_code == 200 and len(r.content) <= MAX_AVATAR_BYTES and _sniff_image(r.content):
            (db.AVATAR_DIR / str(user_id)).write_bytes(r.content)
            with db.connect() as c:
                c.execute("UPDATE users SET has_avatar = 1 WHERE id = ?", (user_id,))
    except httpx.HTTPError:
        pass


# ---------- account resolution ----------
def _upsert_identity(c, user_id: int, provider: str, p: Profile) -> None:
    c.execute(
        """INSERT INTO identities (user_id, provider, subject, display_name, handle, email)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(provider, subject) DO UPDATE SET
             display_name=excluded.display_name, handle=excluded.handle, email=excluded.email""",
        (user_id, provider, p.subject, p.display_name, p.handle, p.email),
    )


def complete_login(provider: str, p: Profile, link_user_id: int | None, http: httpx.Client | None = None):
    """Returns (user_id, created_new_session: bool). Raises OAuthError on conflicts."""
    with db.connect() as c:
        ident = c.execute("SELECT user_id FROM identities WHERE provider = ? AND subject = ?",
                          (provider, p.subject)).fetchone()
        if link_user_id is not None:
            if ident and ident["user_id"] != link_user_id:
                raise OAuthError("identity belongs to another user", "already_linked")
            same = c.execute("SELECT subject FROM identities WHERE user_id = ? AND provider = ?",
                             (link_user_id, provider)).fetchone()
            if same and same["subject"] != p.subject:
                raise OAuthError("user already has an identity for this provider", "provider_already_linked")
            user_id, is_new = link_user_id, False
        elif ident:
            user_id, is_new = ident["user_id"], False
        else:
            user_id = c.execute("INSERT INTO users (display_name, email) VALUES (?, ?)",
                                (p.display_name, p.email)).lastrowid
            is_new = True
        _upsert_identity(c, user_id, provider, p)
        has_avatar = c.execute("SELECT has_avatar FROM users WHERE id = ?", (user_id,)).fetchone()["has_avatar"]
    analytics.record("login", user_id, provider=provider, ok=True,
                     detail="link" if link_user_id is not None else ("new" if is_new else "returning"))
    if (is_new or not has_avatar) and http is not None:
        _store_avatar(http, user_id, p.avatar_url)
    return user_id


# ---------- routes ----------
@router.get("/auth/{provider}/start")
def start(provider: str, request: Request, link: int = 0):
    if provider == "dev":
        if not settings.dev_login:
            raise HTTPException(404)
        user_id = complete_login("dev", Profile(subject="dev", display_name="Dev User"), None)
        resp = RedirectResponse("/", status_code=303)
        auth.set_session_cookie(resp, auth.create_session(user_id))
        return resp

    prov = PROVIDERS.get(provider)
    creds = settings.provider_creds(provider) if prov else None
    if not prov or not creds:
        raise HTTPException(404, "Unknown or unconfigured sign-in provider.")

    link_user_id = None
    if link:
        user = auth.optional_user(request)
        if not user:
            raise HTTPException(401, "Log in first to link another account.")
        link_user_id = user["id"]

    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    with db.connect() as c:
        c.execute("DELETE FROM oauth_states WHERE expires_at < ?", (int(time.time()),))
        c.execute("INSERT INTO oauth_states (state, provider, verifier, link_user_id, expires_at) VALUES (?,?,?,?,?)",
                  (state, provider, verifier, link_user_id, int(time.time()) + STATE_TTL))

    params = {"response_type": "code", "client_id": creds[0], "redirect_uri": _redirect_uri(provider),
              "scope": prov.scope, "state": state, **(prov.extra_params or {})}
    if prov.pkce:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        params |= {"code_challenge": challenge, "code_challenge_method": "S256"}
    url = prov.authorize_url.format(v=settings.facebook_graph_version) + "?" + urlencode(params)
    resp = RedirectResponse(url, status_code=303)
    # Binds the flow to this browser (prevents login-CSRF / state replay from another browser).
    resp.set_cookie(STATE_COOKIE, state, max_age=STATE_TTL, httponly=True, samesite="lax",
                    secure=settings.secure_cookies, path="/auth")
    return resp


@router.get("/auth/{provider}/callback")
def callback(provider: str, request: Request, code: str | None = None, state: str | None = None,
             error: str | None = None):
    prov = PROVIDERS.get(provider)
    creds = settings.provider_creds(provider) if prov else None
    if not prov or not creds:
        raise HTTPException(404)
    if error:
        log.info("%s returned error=%s", provider, error[:100])
        return _back({"auth_error": "cancelled" if error == "access_denied" else "failed"})
    if not code or not state or request.cookies.get(STATE_COOKIE) != state:
        return _back({"auth_error": "other_browser"})

    with db.connect() as c:
        row = c.execute("SELECT * FROM oauth_states WHERE state = ?", (state,)).fetchone()
        c.execute("DELETE FROM oauth_states WHERE state = ?", (state,))  # single use
    if not row or row["provider"] != provider or row["expires_at"] < time.time():
        return _back({"auth_error": "expired"})

    link_user_id = row["link_user_id"]
    if link_user_id is not None:
        current = auth.optional_user(request)
        if not current or current["id"] != link_user_id:
            return _back({"auth_error": "logged_out_linking"})

    try:
        with http_client() as http:
            token = prov.exchange(http, code, row["verifier"], _redirect_uri(provider), creds)
            profile = prov.profile(http, token)
            user_id = complete_login(provider, profile, link_user_id, http)
    except OAuthError as e:
        log.warning("%s sign-in failed: %s", provider, e)
        return _back({"auth_error": e.code})
    except (httpx.HTTPError, KeyError, ValueError) as e:
        log.warning("%s sign-in failed: %s: %s", provider, type(e).__name__, e)
        return _back({"auth_error": "failed"})

    if link_user_id is not None:
        return _back({"linked": provider})
    resp = _back({})
    auth.set_session_cookie(resp, auth.create_session(user_id))
    return resp
