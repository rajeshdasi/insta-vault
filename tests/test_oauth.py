import base64
import dataclasses
import hashlib
import time

import pytest

from app import config, db, oauth
from conftest import login, new_client, start


@pytest.mark.parametrize("provider,host,path,scope,pkce", [
    ("google", "accounts.google.com", "/o/oauth2/v2/auth", "openid email profile", True),
    ("facebook", "www.facebook.com", "/v21.0/dialog/oauth", "public_profile,email", False),
    ("x", "x.com", "/i/oauth2/authorize", "users.read tweet.read", True),
])
def test_start_redirect(client, provider, host, path, scope, pkce):
    r, loc, q = start(client, provider)
    assert (loc.hostname, loc.path) == (host, path)
    assert q["redirect_uri"] == f"http://testserver/auth/{provider}/callback"
    assert q["scope"] == scope and q["response_type"] == "code" and q["state"]
    assert ("code_challenge" in q) == pkce
    assert r.cookies.get(oauth.STATE_COOKIE) == q["state"]
    if pkce:
        with db.connect() as c:
            verifier = c.execute("SELECT verifier FROM oauth_states WHERE state = ?", (q["state"],)).fetchone()[0]
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        assert q["code_challenge"] == expected and q["code_challenge_method"] == "S256"


@pytest.mark.parametrize("provider,name,handle", [
    ("google", "Gina Google", None), ("facebook", "Fay Facebook", None), ("x", "Xavier", "xav"),
])
def test_full_login(client, fake_oauth, provider, name, handle):
    r = login(client, provider)
    assert r.headers["location"] == "/"
    me = client.get("/api/me").json()
    assert me["name"] == name
    assert [i["provider"] for i in me["identities"]] == [provider]
    assert me["identities"][0]["handle"] == handle
    assert me["avatar_url"] == "/api/avatar"
    a = client.get("/api/avatar")
    assert a.status_code == 200 and a.headers["content-type"] == "image/png"
    assert me["is_admin"] is False


def test_x_uses_basic_auth_and_large_avatar(client, fake_oauth):
    login(client, "x")
    tok = next(r for r in fake_oauth.requests if r.url.path == "/2/oauth2/token")
    assert tok.headers["authorization"] == "Basic " + base64.b64encode(b"xid:xsecret").decode()
    assert b"code_verifier=" in tok.content
    img = next(r for r in fake_oauth.requests if r.url.host == "img.example.com")
    assert img.url.path == "/x_400x400.png"


def test_google_unverified_email_dropped(client, fake_oauth):
    fake_oauth.profiles["google"]["email_verified"] = False
    login(client, "google")
    me = client.get("/api/me").json()
    assert me["email"] is None and me["identities"][0]["email"] is None


def test_relogin_same_user(fake_oauth):
    a, b = new_client(), new_client()
    login(a, "google")
    login(b, "google")
    assert a.get("/api/me").json()["id"] == b.get("/api/me").json()["id"]
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def _auth_error(r):
    assert r.status_code == 303
    assert "auth_error=" in r.headers["location"]
    return r


def test_callback_rejects_missing_or_wrong_state_cookie(client, fake_oauth):
    _, _, q = start(client, "google")
    other = new_client()
    _auth_error(other.get("/auth/google/callback", params={"code": "c", "state": q["state"]}))
    client.cookies.set(oauth.STATE_COOKIE, "nope", path="/auth")
    _auth_error(client.get("/auth/google/callback", params={"code": "c", "state": q["state"]}))
    assert client.get("/api/me").status_code == 401


def test_state_is_single_use(client, fake_oauth):
    _, _, q = start(client, "google")
    client.get("/auth/google/callback", params={"code": "c", "state": q["state"]})
    client.post("/api/logout")
    client.cookies.set(oauth.STATE_COOKIE, q["state"], path="/auth")
    _auth_error(client.get("/auth/google/callback", params={"code": "c", "state": q["state"]}))
    assert client.get("/api/me").status_code == 401


def test_expired_state(client, fake_oauth):
    _, _, q = start(client, "google")
    with db.connect() as c:
        c.execute("UPDATE oauth_states SET expires_at = ?", (int(time.time()) - 1,))
    _auth_error(client.get("/auth/google/callback", params={"code": "c", "state": q["state"]}))


def test_state_for_other_provider(client, fake_oauth):
    _, _, q = start(client, "google")
    _auth_error(client.get("/auth/x/callback", params={"code": "c", "state": q["state"]}))
    assert client.get("/api/me").status_code == 401


def test_access_denied(client, fake_oauth):
    _, _, q = start(client, "google")
    r = _auth_error(client.get("/auth/google/callback", params={"error": "access_denied", "state": q["state"]}))
    assert "cancelled" in r.headers["location"]


def test_provider_error_bubbles(client, fake_oauth, monkeypatch):
    import httpx
    monkeypatch.setattr(oauth, "http_client", lambda: httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(400, json={"error": "invalid_grant"}))))
    _, _, q = start(client, "google")
    r = _auth_error(client.get("/auth/google/callback", params={"code": "c", "state": q["state"]}))
    assert r.headers["location"] == "/?auth_error=failed"   # provider text never reaches the page


def test_unknown_and_unconfigured_providers(client, monkeypatch):
    assert client.get("/auth/github/start").status_code == 404
    monkeypatch.delenv("X_CLIENT_ID")
    assert client.get("/auth/x/start").status_code == 404
    assert client.get("/auth/x/callback?code=a&state=b").status_code == 404
    assert "x" not in [p["id"] for p in client.get("/api/auth/providers").json()]


def test_dev_login(client, monkeypatch):
    assert {p["id"] for p in client.get("/api/auth/providers").json()} == {"google", "facebook", "x", "dev"}
    r = client.get("/auth/dev/start")
    assert r.status_code == 303
    me = client.get("/api/me").json()
    assert me["name"] == "Dev User" and me["is_admin"] is True

    monkeypatch.setattr(oauth, "settings", dataclasses.replace(config.settings, dev_login=False))
    c2 = new_client()
    assert c2.get("/auth/dev/start").status_code == 404
    assert "dev" not in [p["id"] for p in c2.get("/api/auth/providers").json()]


def test_link_requires_login(client):
    assert client.get("/auth/google/start?link=1").status_code == 401


def test_link_and_unlink(client, fake_oauth):
    login(client, "google")
    gid = client.get("/api/me").json()["identities"][0]["id"]
    assert client.delete(f"/api/identities/{gid}").status_code == 400  # only sign-in method
    r = login(client, "x", link=True)
    assert "linked=x" in r.headers["location"]
    me = client.get("/api/me").json()
    ids = {i["provider"]: i["id"] for i in me["identities"]}
    assert set(me["admin_ids"]) == {f"{i['provider']}:{i['subject']}" for i in me["identities"]}
    assert sorted(i["provider"] for i in me["identities"]) == ["google", "x"]
    # logging in with X now lands in the same account
    other = new_client()
    login(other, "x")
    assert other.get("/api/me").json()["id"] == me["id"]
    assert client.delete("/api/identities/999999").status_code == 404
    assert client.delete(f"/api/identities/{ids['x']}").status_code == 200
    assert client.delete(f"/api/identities/{ids['google']}").status_code == 400


def test_link_identity_owned_by_someone_else(fake_oauth):
    a, b = new_client(), new_client()
    login(a, "google")
    login(b, "x")
    r = login(a, "x", link=True)
    assert r.headers["location"] == "/?auth_error=already_linked"
    assert [i["provider"] for i in a.get("/api/me").json()["identities"]] == ["google"]


def test_link_state_from_other_session_rejected(fake_oauth):
    a = new_client()
    login(a, "google")
    _, _, q = start(a, "x", link=True)
    a.post("/api/logout")
    r = a.get("/auth/x/callback", params={"code": "c", "state": q["state"]})
    assert "auth_error=" in r.headers["location"]
    assert a.get("/api/me").status_code == 401


def test_logout(client, fake_oauth):
    login(client, "google")
    assert client.post("/api/logout").status_code == 200
    assert client.get("/api/me").status_code == 401
