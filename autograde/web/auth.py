"""Password-only login for the dashboard (one shared password, no user id).

The password comes from the AUTOGRADE_PASSWORD env var, or from the first line
of the file named by AUTOGRADE_PASSWORD_FILE (default: .dashboard-password next to
the database, e.g. data/.dashboard-password).
It is never stored in the repo. If neither is set, auth is disabled; that is
only acceptable when the server listens on localhost.

A successful login sets an HttpOnly cookie holding an HMAC-signed expiry time.
The signing key is derived from the password plus a random per-install secret,
so changing the password logs everyone out.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import os
import secrets
import time
from pathlib import Path

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

COOKIE = "autograde_session"
SESSION_SECONDS = 7 * 24 * 3600
OPEN_PATHS = ("/login", "/logout", "/healthz")
# simple brute-force brake: per client address, failures within the window
_FAIL_WINDOW = 600
_FAIL_LIMIT = 10  # per client address
_MAX_TRACKED = 10_000  # bound memory; oldest clients are dropped first


def load_password(db_path: str | Path | None = None) -> str | None:
    pw = (os.environ.get("AUTOGRADE_PASSWORD") or "").strip()
    if pw:
        return pw
    default = (Path(db_path).resolve().parent if db_path else Path("data")) / ".dashboard-password"
    path = Path(os.environ.get("AUTOGRADE_PASSWORD_FILE") or default)
    if path.is_file():
        line = path.read_text(encoding="utf-8").splitlines()
        if line and line[0].strip():
            return line[0].strip()
    return None


def _install_secret(db_path: str) -> bytes:
    p = Path(db_path).with_name(".dashboard-secret")
    if not p.exists():
        p.write_text(secrets.token_hex(32))
        p.chmod(0o600)
    return p.read_text().strip().encode()


class PasswordAuth:
    def __init__(self, password: str, db_path: str):
        self.password = password
        self.key = hashlib.sha256(_install_secret(db_path) + b"|" + password.encode()).digest()
        self._fails: dict[str, list[float]] = {}

    def make_token(self) -> str:
        exp = str(int(time.time()) + SESSION_SECONDS)
        sig = hmac.new(self.key, exp.encode(), hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def valid(self, token: str | None) -> bool:
        if not token or "." not in token:
            return False
        exp, sig = token.split(".", 1)
        if not (exp.isascii() and sig.isascii() and exp.isdigit()):
            return False
        good = hmac.new(self.key, exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig.encode(), good.encode()) and int(exp) > time.time()

    def check_password(self, client: str, attempt: str) -> bool | None:
        """True/False, or None when the client is locked out."""
        now = time.time()
        self._fails = {c: ts for c, ts in ((c, [t for t in ts if now - t < _FAIL_WINDOW])
                                           for c, ts in self._fails.items()) if ts}
        if len(self._fails) > _MAX_TRACKED:
            for c in sorted(self._fails, key=lambda c: self._fails[c][-1])[: len(self._fails) - _MAX_TRACKED]:
                del self._fails[c]
        fails = self._fails.setdefault(client, [])
        # No global cap: it would let anyone lock every grader out.
        if len(fails) >= _FAIL_LIMIT:
            return None
        ok = hmac.compare_digest(attempt.encode(), self.password.encode())
        if not ok:
            fails.append(now)
        return ok


def _client(request: Request) -> str:
    """Client address for rate limiting. cf-connecting-ip is set by Cloudflare and is
    trusted only when the connection comes from the local cloudflared process."""
    peer = request.client.host if request.client else "?"
    if peer in ("127.0.0.1", "::1"):
        return request.headers.get("cf-connecting-ip") or peer
    return peer


def _login_page(error: str = "", next_url: str = "/") -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return HTMLResponse(f"""<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Autograde · login</title>
<style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#f4f2ee;
font:15px/1.4 system-ui,-apple-system,"Apple SD Gothic Neo","Malgun Gothic","Noto Sans KR",sans-serif;color:#1d1d1b}}
form{{background:#fff;padding:28px 32px;border:1px solid #ddd8cf;border-radius:10px;width:280px}}
h1{{font-size:18px;margin:0 0 16px}} input{{width:100%;box-sizing:border-box;padding:9px 10px;font:inherit;
border:1px solid #bdb6aa;border-radius:6px}} button{{margin-top:12px;width:100%;padding:9px;font:inherit;
border:0;border-radius:6px;background:#1d1d1b;color:#fff;cursor:pointer}} .err{{color:#a3261b;margin:0 0 10px}}
</style></head><body><form method="post" action="/login">
<h1>Autograde</h1>{err}
<input type="password" name="password" placeholder="Password" autofocus autocomplete="current-password" aria-label="Password">
<input type="hidden" name="next" value="{html.escape(next_url)}">
<button type="submit">Sign in</button></form></body></html>""",
                        status_code=401 if error else 200)


def install(app, db_path: str) -> PasswordAuth | None:
    """Add login routes and the auth middleware to a FastAPI app."""
    password = load_password(db_path)
    if not password:
        return None
    auth = PasswordAuth(password, db_path)

    @app.get("/login", include_in_schema=False)
    async def login_form(next: str = "/"):
        return _login_page(next_url=next)

    @app.post("/login", include_in_schema=False)
    async def login_submit(request: Request):
        form = await request.form()
        nxt = str(form.get("next") or "/")
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        ok = auth.check_password(_client(request), str(form.get("password") or ""))
        if ok is None:
            return _login_page("Too many attempts. Try again in a few minutes.", nxt)
        if not ok:
            return _login_page("Wrong password.", nxt)
        resp = RedirectResponse(nxt, status_code=303)
        secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
        resp.set_cookie(COOKIE, auth.make_token(), max_age=SESSION_SECONDS, httponly=True,
                        samesite="lax", secure=secure)
        return resp

    @app.get("/logout", include_in_schema=False)
    async def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"ok": True}

    class _Gate(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next) -> Response:
            path = request.url.path
            if path in OPEN_PATHS or auth.valid(request.cookies.get(COOKIE)):
                return await call_next(request)
            if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
                from urllib.parse import quote
                return RedirectResponse(f"/login?next={quote(str(request.url.path))}", status_code=303)
            return Response("authentication required", status_code=401)

    app.add_middleware(_Gate)
    return auth
