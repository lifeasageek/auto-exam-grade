"""Tests for autograde/web/auth.py (password-only dashboard login).

The module is exercised against a minimal FastAPI app built here, not app.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from autograde.web import auth as authmod

PW = "correct horse battery staple"
HTML = {"accept": "text/html,application/xhtml+xml"}


# ---------------------------------------------------------------- fixtures

@pytest.fixture
def no_pw_env(monkeypatch, tmp_path):
    """No password from either source."""
    monkeypatch.delenv("AUTOGRADE_PASSWORD", raising=False)
    monkeypatch.setenv("AUTOGRADE_PASSWORD_FILE", str(tmp_path / "does-not-exist"))


def build_app(tmp_path: Path):
    app = FastAPI()
    db_path = tmp_path / "db" / "autograde.sqlite"
    db_path.parent.mkdir(exist_ok=True)
    static = tmp_path / "static"
    static.mkdir(exist_ok=True)
    (static / "app.css").write_text("body{}")

    @app.get("/")
    async def home():
        return HTMLResponse("<h1>dashboard</h1>")

    @app.get("/exam")
    async def exam():
        return HTMLResponse("<h1>exam secrets</h1>")

    @app.get("/api/scores")
    async def scores():
        return {"scores": [1, 2, 3]}

    @app.post("/api/scores")
    async def post_scores():
        return {"saved": True}

    @app.get("/sheet/{sid}/page/{n}.png")
    async def page_image(sid: int, n: int):
        return Response(b"\x89PNG fake", media_type="image/png")

    a = authmod.install(app, str(db_path))
    app.mount("/static", StaticFiles(directory=static), name="static")
    return app, a


@pytest.fixture
def env_pw(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTOGRADE_PASSWORD", PW)
    monkeypatch.setenv("AUTOGRADE_PASSWORD_FILE", str(tmp_path / "does-not-exist"))


@pytest.fixture
def secured(env_pw, tmp_path):
    app, a = build_app(tmp_path)
    assert a is not None
    client = TestClient(app, follow_redirects=False, client=("127.0.0.1", 50000))  # like cloudflared
    return app, a, client


def login(client, password=PW, next_url="/", ip="203.0.113.7", proto=None):
    headers = {"cf-connecting-ip": ip}
    if proto:
        headers["x-forwarded-proto"] = proto
    return client.post("/login", data={"password": password, "next": next_url}, headers=headers)


def raw_request(app, path: str, method="GET", headers=None):
    """Send a request straight to the ASGI app, bypassing any client-side
    URL normalisation (so dot-segments and odd paths reach the server as is)."""
    hdrs = [(k.lower().encode(), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": b"", "headers": hdrs,
        "client": ("198.51.100.1", 1234), "server": ("testserver", 80),
    }
    out = {"status": None, "headers": [], "body": b""}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = msg["headers"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    asyncio.run(app(scope, receive, send))
    return out


# ---------------------------------------------------------------- password sources

def test_no_password_disables_auth(no_pw_env, tmp_path):
    assert authmod.load_password() is None
    app, a = build_app(tmp_path)
    assert a is None
    c = TestClient(app, follow_redirects=False)
    assert c.get("/exam", headers=HTML).status_code == 200
    assert c.get("/api/scores").json() == {"scores": [1, 2, 3]}
    assert c.post("/api/scores").status_code == 200
    # no login route is added
    assert c.get("/login").status_code == 404


def test_empty_env_and_blank_file_disable_auth(monkeypatch, tmp_path):
    f = tmp_path / "pw"
    f.write_text("\n\nsecond-line-is-ignored\n")
    monkeypatch.setenv("AUTOGRADE_PASSWORD", "")
    monkeypatch.setenv("AUTOGRADE_PASSWORD_FILE", str(f))
    assert authmod.load_password() is None


def test_password_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTOGRADE_PASSWORD", f"  {PW}  ")
    monkeypatch.setenv("AUTOGRADE_PASSWORD_FILE", str(tmp_path / "nope"))
    assert authmod.load_password() == PW


def test_password_from_file(monkeypatch, tmp_path):
    f = tmp_path / "pw"
    f.write_text(f"{PW}\nignored second line\n", encoding="utf-8")
    monkeypatch.delenv("AUTOGRADE_PASSWORD", raising=False)
    monkeypatch.setenv("AUTOGRADE_PASSWORD_FILE", str(f))
    assert authmod.load_password() == PW
    app, a = build_app(tmp_path)
    c = TestClient(app, follow_redirects=False)
    assert c.get("/api/scores").status_code == 401
    r = login(c)
    assert r.status_code == 303
    assert authmod.COOKIE in r.cookies


def test_env_takes_precedence_over_file(monkeypatch, tmp_path):
    f = tmp_path / "pw"
    f.write_text("from-file\n")
    monkeypatch.setenv("AUTOGRADE_PASSWORD", "from-env")
    monkeypatch.setenv("AUTOGRADE_PASSWORD_FILE", str(f))
    assert authmod.load_password() == "from-env"


def test_whitespace_env_does_not_disable_auth_when_file_has_password(monkeypatch, tmp_path):
    f = tmp_path / "pw"
    f.write_text(f"{PW}\n")
    monkeypatch.setenv("AUTOGRADE_PASSWORD", "   ")
    monkeypatch.setenv("AUTOGRADE_PASSWORD_FILE", str(f))
    app, a = build_app(tmp_path)
    c = TestClient(app, follow_redirects=False)
    assert c.get("/api/scores").status_code == 401


def test_install_secret_is_private_and_stable(env_pw, tmp_path):
    _, a1 = build_app(tmp_path)
    secret = tmp_path / "db" / ".dashboard-secret"
    assert secret.is_file()
    assert secret.stat().st_mode & 0o777 == 0o600
    _, a2 = build_app(tmp_path)
    assert a1.key == a2.key  # same install + same password -> same key across restarts
    assert a2.valid(a1.make_token())


# ---------------------------------------------------------------- gate without cookie

def test_html_get_redirects_to_login_with_next(secured):
    _, _, c = secured
    r = c.get("/exam", headers=HTML)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=/exam"


def test_api_get_and_post_without_cookie_get_401(secured):
    _, _, c = secured
    r = c.get("/api/scores")
    assert r.status_code == 401
    assert "scores" not in r.text
    assert c.post("/api/scores").status_code == 401
    # a POST that claims to accept HTML still gets 401, not a redirect
    assert c.post("/api/scores", headers=HTML).status_code == 401


def test_login_page_is_open_and_escapes_next(secured):
    _, _, c = secured
    r = c.get("/login", params={"next": '/x"><script>alert(1)</script>'})
    assert r.status_code == 200
    assert 'type="password"' in r.text
    assert "<script>alert(1)</script>" not in r.text


def test_healthz_is_open(secured):
    _, _, c = secured
    r = c.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"ok": True}


# ---------------------------------------------------------------- login

def test_wrong_password_401_no_cookie(secured):
    _, _, c = secured
    r = login(c, password="nope")
    assert r.status_code == 401
    assert "Wrong password" in r.text
    assert authmod.COOKIE not in r.cookies
    assert "set-cookie" not in r.headers
    assert c.get("/api/scores").status_code == 401


def test_empty_password_rejected(secured):
    _, _, c = secured
    r = c.post("/login", data={"next": "/"})
    assert r.status_code == 401
    assert "set-cookie" not in r.headers


def test_right_password_redirects_to_next_with_httponly_cookie(secured):
    _, a, c = secured
    r = login(c, next_url="/exam")
    assert r.status_code == 303
    assert r.headers["location"] == "/exam"
    sc = r.headers["set-cookie"]
    assert sc.startswith(f"{authmod.COOKIE}=")
    assert "httponly" in sc.lower()
    assert "samesite=lax" in sc.lower()
    assert "secure" not in sc.lower()  # plain http, no forwarded proto
    token = r.cookies[authmod.COOKIE]
    assert a.valid(token)
    # the cookie now opens protected routes
    c.cookies.set(authmod.COOKIE, token)
    assert c.get("/exam", headers=HTML).status_code == 200
    assert c.get("/api/scores").json() == {"scores": [1, 2, 3]}
    assert c.post("/api/scores").json() == {"saved": True}


def test_cookie_secure_behind_https_proxy(secured):
    _, _, c = secured
    r = login(c, proto="https")
    assert r.status_code == 303
    sc = r.headers["set-cookie"].lower()
    assert "secure" in sc and "httponly" in sc


@pytest.mark.parametrize("bad_next", [
    "//evil.com",
    "//evil.com/path",
    "https://evil.com",
    "http://evil.com/",
    "evil.com",
    "javascript:alert(1)",
])
def test_open_redirect_blocked(secured, bad_next):
    _, _, c = secured
    r = login(c, next_url=bad_next)
    assert r.status_code == 303
    assert r.headers["location"] == "/"


@pytest.mark.parametrize("tricky", ["/\\evil.com", "/\t/evil.com", "/\n/evil.com"])
def test_backslash_and_whitespace_next_cannot_become_protocol_relative(secured, tricky):
    # Browsers treat "/\host" and "/<TAB>/host" as "//host". Starlette percent-encodes
    # these characters in Location, which neutralises them; assert that stays true.
    _, _, c = secured
    r = login(c, next_url=tricky)
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("/")
    assert not loc.startswith("//")
    assert "\\" not in loc and "\t" not in loc and "\n" not in loc


# ---------------------------------------------------------------- tokens

def _sign(a, exp: str) -> str:
    return f"{exp}." + hmac.new(a.key, exp.encode(), hashlib.sha256).hexdigest()


@pytest.mark.parametrize("token", [
    "",
    "garbage",
    "9999999999.",
    "9999999999.deadbeef",
    ".",
])
def test_garbage_tokens_rejected(secured, token):
    _, a, c = secured
    assert not a.valid(token)
    c.cookies.set(authmod.COOKIE, token)
    assert c.get("/api/scores").status_code == 401


def test_tampered_token_rejected(secured):
    _, a, c = secured
    good = a.make_token()
    exp, sig = good.split(".", 1)
    # extend the expiry but keep the old signature
    forged = f"{int(exp) + 10**6}.{sig}"
    flipped = f"{exp}.{sig[:-1]}{'0' if sig[-1] != '0' else '1'}"
    for t in (forged, flipped, good + "x"):
        assert not a.valid(t)
        c.cookies.set(authmod.COOKIE, t)
        assert c.get("/api/scores").status_code == 401
    c.cookies.set(authmod.COOKIE, good)
    assert c.get("/api/scores").status_code == 200


def test_expired_token_rejected(secured, monkeypatch):
    _, a, c = secured
    expired = _sign(a, str(int(time.time()) - 1))
    assert not a.valid(expired)
    c.cookies.set(authmod.COOKIE, expired)
    assert c.get("/api/scores").status_code == 401


def test_token_expires_after_session_lifetime(secured, monkeypatch):
    _, a, c = secured
    token = a.make_token()
    assert a.valid(token)
    real = time.time
    monkeypatch.setattr(authmod.time, "time", lambda: real() + authmod.SESSION_SECONDS + 5)
    assert not a.valid(token)
    c.cookies.set(authmod.COOKIE, token)
    assert c.get("/api/scores").status_code == 401


def test_token_signed_with_other_key_rejected(secured):
    _, a, c = secured
    other = hashlib.sha256(b"other").digest()
    exp = str(int(time.time()) + 3600)
    t = f"{exp}." + hmac.new(other, exp.encode(), hashlib.sha256).hexdigest()
    assert not a.valid(t)


def test_non_ascii_cookie_gives_401_not_500(secured):
    app, _, _ = secured
    r = raw_request(app, "/api/scores",
                    headers={"cookie": f"{authmod.COOKIE}=9999999999.\xe9\xe9"})
    assert r["status"] == 401


def test_password_change_invalidates_old_cookies(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTOGRADE_PASSWORD_FILE", str(tmp_path / "nope"))
    monkeypatch.setenv("AUTOGRADE_PASSWORD", "old-password")
    app1, _ = build_app(tmp_path)
    c1 = TestClient(app1, follow_redirects=False)
    token = login(c1, password="old-password").cookies[authmod.COOKIE]
    c1.cookies.set(authmod.COOKIE, token)
    assert c1.get("/api/scores").status_code == 200

    # restart with a new password, same install (same db dir / secret)
    monkeypatch.setenv("AUTOGRADE_PASSWORD", "new-password")
    app2, a2 = build_app(tmp_path)
    assert not a2.valid(token)
    c2 = TestClient(app2, follow_redirects=False)
    c2.cookies.set(authmod.COOKIE, token)
    assert c2.get("/api/scores").status_code == 401
    assert login(c2, password="old-password").status_code == 401
    assert login(c2, password="new-password").status_code == 303


def test_tokens_do_not_carry_across_installs(env_pw, tmp_path):
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    _, a1 = build_app(tmp_path / "one")
    _, a2 = build_app(tmp_path / "two")
    assert not a2.valid(a1.make_token())


# ---------------------------------------------------------------- lockout

def test_lockout_after_repeated_failures_per_client_ip(secured):
    _, _, c = secured
    attacker, victim = "203.0.113.66", "198.51.100.20"
    for _ in range(authmod._FAIL_LIMIT):
        r = login(c, password="guess", ip=attacker)
        assert r.status_code == 401
        assert "Wrong password" in r.text
    # locked out: even the right password is refused, and no cookie is set
    r = login(c, password=PW, ip=attacker)
    assert r.status_code == 401
    assert "Too many attempts" in r.text
    assert "set-cookie" not in r.headers
    # a different client is unaffected
    r = login(c, password=PW, ip=victim)
    assert r.status_code == 303
    assert authmod.COOKIE in r.cookies


def test_lockout_expires_after_window(secured, monkeypatch):
    _, _, c = secured
    ip = "203.0.113.67"
    for _ in range(authmod._FAIL_LIMIT):
        login(c, password="guess", ip=ip)
    assert "Too many attempts" in login(c, password=PW, ip=ip).text
    real = time.time
    monkeypatch.setattr(authmod.time, "time", lambda: real() + authmod._FAIL_WINDOW + 1)
    assert login(c, password=PW, ip=ip).status_code == 303


def test_fewer_failures_than_limit_do_not_lock(secured):
    _, _, c = secured
    ip = "203.0.113.68"
    for _ in range(authmod._FAIL_LIMIT - 1):
        login(c, password="guess", ip=ip)
    assert login(c, password=PW, ip=ip).status_code == 303


def test_rotating_cf_connecting_ip_from_same_socket_does_not_bypass_lockout(secured):
    """A client that reaches the origin directly (not via the local cloudflared)
    cannot dodge the lockout by rotating cf-connecting-ip: the socket peer is used."""
    app, _, _ = secured
    direct = TestClient(app, follow_redirects=False, client=("198.51.100.66", 4444))
    for i in range(authmod._FAIL_LIMIT * 3):
        login(direct, password="guess", ip=f"10.0.{i // 250}.{i % 250}")
    r = login(direct, password=PW, ip="10.9.9.9")
    assert "Too many attempts" in r.text


# ---------------------------------------------------------------- logout

def test_logout_clears_cookie_and_redirects(secured):
    _, _, c = secured
    token = login(c).cookies[authmod.COOKIE]
    c.cookies.set(authmod.COOKIE, token)
    r = c.get("/logout")
    assert r.status_code == 303
    assert r.headers["location"] == "/login"
    sc = r.headers["set-cookie"]
    assert sc.startswith(f"{authmod.COOKIE}=")
    assert "max-age=0" in sc.lower() or "expires=thu, 01 jan 1970" in sc.lower()
    # a browser drops the cookie: subsequent requests are unauthenticated
    c.cookies.clear()
    assert c.get("/api/scores").status_code == 401


def test_logout_open_without_cookie(secured):
    _, _, c = secured
    assert c.get("/logout").status_code == 303


@pytest.mark.xfail(strict=True, reason=(
    "WEAKNESS: tokens are stateless; /logout only asks the browser to delete the cookie. "
    "A copied/stolen cookie stays valid for the full 7-day SESSION_SECONDS after logout, "
    "and the only revocation is changing the password (or deleting .dashboard-secret)."))
def test_logout_revokes_token_server_side(secured):
    _, _, c = secured
    token = login(c).cookies[authmod.COOKIE]
    c.cookies.set(authmod.COOKIE, token)
    c.get("/logout")
    c.cookies.set(authmod.COOKIE, token)  # replay the old cookie
    assert c.get("/api/scores").status_code == 401


# ---------------------------------------------------------------- no path bypass

def test_static_files_protected(secured):
    _, a, c = secured
    assert c.get("/static/app.css").status_code == 401
    assert c.get("/static/app.css", headers=HTML).status_code == 303
    c.cookies.set(authmod.COOKIE, a.make_token())
    r = c.get("/static/app.css")
    assert r.status_code == 200 and r.text == "body{}"


def test_image_endpoint_protected(secured):
    _, a, c = secured
    r = c.get("/sheet/1/page/1.png", headers={"accept": "image/avif,image/webp,*/*"})
    assert r.status_code == 401
    assert b"PNG" not in r.content
    c.cookies.set(authmod.COOKIE, a.make_token())
    r = c.get("/sheet/1/page/1.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"


@pytest.mark.parametrize("path", [
    "/login/../exam",
    "/login/../api/scores",
    "/healthz/../exam",
    "/logout/../api/scores",
    "/login/",
    "/healthz/",
    "/login/x",
    "/LOGIN",
    "/login%2F..%2Fexam",
    "/static/../exam",
    "/./exam",
    "//exam",
    "/exam/",
    "/login;/../exam",
])
def test_no_path_bypass(secured, path):
    app, _, _ = secured
    for headers in ({}, HTML):
        r = raw_request(app, path, headers=headers)
        assert r["status"] in (401, 303), (path, r["status"])
        assert b"secrets" not in r["body"] and b"scores" not in r["body"]
        if r["status"] == 303:
            loc = dict(r["headers"])[b"location"].decode()
            assert loc.startswith("/login?next=")


@pytest.mark.parametrize("method", ["HEAD", "OPTIONS", "PUT", "DELETE", "PATCH"])
def test_other_methods_protected(secured, method):
    app, _, _ = secured
    r = raw_request(app, "/api/scores", method=method, headers=HTML)
    assert r["status"] == 401


def test_open_paths_are_exact(secured):
    assert authmod.OPEN_PATHS == ("/login", "/logout", "/healthz")


def test_cf_connecting_ip_trusted_only_from_loopback():
    from starlette.requests import Request
    def req(peer, ip):
        return Request({"type": "http", "client": (peer, 1), "headers": [(b"cf-connecting-ip", ip.encode())]})
    assert authmod._client(req("127.0.0.1", "203.0.113.9")) == "203.0.113.9"
    assert authmod._client(req("198.51.100.7", "203.0.113.9")) == "198.51.100.7"


def test_failed_logins_from_many_clients_do_not_lock_out_others(secured):
    _, _, c = secured
    for i in range(150):
        login(c, password="guess", ip=f"203.0.113.{i % 250}")
    r = login(c, password=PW, ip="198.51.100.20")
    assert r.status_code == 303
