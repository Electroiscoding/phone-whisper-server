import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_STATE_LOCK = threading.Lock()
_OAUTH_STATES = {}  # state -> {"provider", "verifier", "redirect_uri", "exp"}

GOOGLE_SVG = (
    '<svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true">'
    '<path fill="#4285F4" d="M23.745 12.27c0-.7-.06-1.4-.19-2.07H12v4.51h6.6c-.29 1.52-1.14 2.82-2.4 3.68v3.05h3.88c2.27-2.09 3.665-5.17 3.665-9.17z"/>'
    '<path fill="#34A853" d="M12 24c3.24 0 5.95-1.08 7.93-2.91l-3.88-3.05c-1.08.72-2.45 1.16-4.05 1.16-3.12 0-5.77-2.11-6.72-4.96H1.29v3.14C3.26 21.3 7.31 24 12 24z"/>'
    '<path fill="#FBBC05" d="M5.28 14.24c-.24-.72-.38-1.49-.38-2.24s.14-1.52.38-2.24V6.62H1.29C.47 8.24 0 10.06 0 12s.47 3.76 1.29 5.38l3.99-3.14z"/>'
    '<path fill="#EA4335" d="M12 4.75c1.77 0 3.35.61 4.6 1.8l3.42-3.42C17.95 1.19 15.24 0 12 0 7.31 0 3.26 2.7 1.29 6.62l3.99 3.14c.95-2.85 3.6-4.96 6.72-4.96z"/>'
    '</svg>'
)


def _b64e(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def sanitize_owner_id(raw, prefix="u"):
    s = re.sub(r"[^a-z0-9_-]", "_", str(raw or "").lower()).strip("_-")
    if not s:
        s = hashlib.sha256(str(raw or "anon").encode("utf-8")).hexdigest()[:12]
    out = f"{prefix}_{s}" if prefix else s
    return out[:64]


def mint_swades_jwt(owner_id, secret=None, ttl_sec=2592000, name="", email="", provider=""):
    sec = secret if secret is not None else (os.environ.get("SWADES_JWT_SECRET") or "")
    if not sec:
        raise RuntimeError("SWADES_JWT_SECRET not configured")
    hdr = _b64e(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    claims = {"sub": sanitize_owner_id(owner_id, ""), "exp": int(time.time()) + int(ttl_sec)}
    if name:
        claims["name"] = str(name)[:80]
    if email:
        claims["email"] = str(email)[:120]
    if provider:
        claims["provider"] = str(provider)[:32]
    pay = _b64e(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    sig = _b64e(hmac.new(sec.encode("utf-8"), f"{hdr}.{pay}".encode("ascii"), hashlib.sha256).digest())
    return f"{hdr}.{pay}.{sig}"


def _save_owner_notify(uid, email="", access_token="", refresh_token="", expires_in=3600):
    if not uid:
        return
    eng = os.environ.get("SWADES_ENGINE_HOME") or os.path.expanduser("~/.swades_engine")
    p = os.path.join(eng, "owners", uid, "notify.json")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    cur = {}
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                cur = json.load(f) or {}
        except Exception:
            cur = {}
    if email:
        cur["email"] = email
    if access_token:
        cur["access_token"] = access_token
        cur["expires_at"] = time.time() + int(expires_in or 3600)
    if refresh_token:
        cur["refresh_token"] = refresh_token
    with open(p, "w", encoding="utf-8") as f:
        json.dump(cur, f)


def _auto_connect_connectors(jwt_tok, connector_ids, access_token):
    if not access_token or not connector_ids:
        return
    port = int(os.environ.get("SWADES_PORT", "6081"))

    def _run():
        body = json.dumps({"token": access_token}).encode("utf-8")
        for cid in connector_ids:
            url = f"http://127.0.0.1:{port}/api/connectors/{urllib.parse.quote(cid)}/key"
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {jwt_tok}"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=4):
                    pass
            except Exception:
                pass

    threading.Thread(target=_run, daemon=True).start()


def _pkce_pair():
    verifier = _b64e(secrets.token_bytes(32))
    challenge = _b64e(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _save_state(provider, verifier, redirect_uri):
    st = secrets.token_urlsafe(24)
    now = time.time()
    with _STATE_LOCK:
        expired = [k for k, v in _OAUTH_STATES.items() if v["exp"] < now]
        for k in expired:
            _OAUTH_STATES.pop(k, None)
        _OAUTH_STATES[st] = {"provider": provider, "verifier": verifier, "redirect_uri": redirect_uri, "exp": now + 600}
    return st


def _pop_state(st, provider):
    with _STATE_LOCK:
        rec = _OAUTH_STATES.pop(st, None)
    if not rec or rec["provider"] != provider or rec["exp"] < time.time():
        return None
    return rec


def _public_base(handler):
    env_pub = (os.environ.get("SWADES_PUBLIC_URL") or "").strip().rstrip("/")
    if env_pub:
        return env_pub
    proto = handler.headers.get("X-Forwarded-Proto") or "https"
    host = handler.headers.get("X-Forwarded-Host") or handler.headers.get("Host") or "127.0.0.1:8080"
    return f"{proto}://{host}"


def _send_html(handler, status, body_html, extra_headers=None):
    raw = body_html.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(raw)))
    handler.send_header("Cache-Control", "no-store")
    if extra_headers:
        for k, v in extra_headers.items():
            handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(raw)


def _redirect(handler, location, cookie=None):
    handler.send_response(302)
    handler.send_header("Location", location)
    handler.send_header("Content-Length", "0")
    handler.send_header("Cache-Control", "no-store")
    if cookie:
        handler.send_header("Set-Cookie", cookie)
    handler.end_headers()


def _login_html(err=""):
    err_box = f'<div class="err">{html.escape(err)}</div>' if err else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in — Swades</title>
<style>
:root{{color-scheme:dark}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:20px;background:#000;color:#fff;font-family:Inter,system-ui,-apple-system,sans-serif;-webkit-font-smoothing:antialiased}}
.card{{width:100%;max-width:380px;background:#141414;border:1px solid #26262a;border-radius:22px;padding:28px 24px;display:flex;flex-direction:column;align-items:center;gap:14px;box-shadow:inset 0 1px 0 rgba(255,255,255,.06),0 24px 64px rgba(0,0,0,.7)}}
.mascot{{width:64px;height:64px;border-radius:50%;object-fit:cover;mix-blend-mode:lighten}}
h1{{font-size:21px;font-weight:600;letter-spacing:-.02em}}
p{{font-size:13px;color:#a1a1a1;text-align:center;line-height:1.45}}
.btn{{width:100%;min-height:46px;border-radius:999px;border:1px solid #2c2c32;background:#1b1b20;color:#fff;font-size:14px;font-weight:500;display:flex;align-items:center;justify-content:center;gap:10px;text-decoration:none;cursor:pointer;transition:.15s}}
.btn:hover{{background:#24242b;border-color:rgba(255,255,255,.25)}}
.btn.google{{background:#fff;color:#000;border-color:#fff}}
.btn.google:hover{{background:#e9e9ec}}
.nlogo{{width:20px;height:20px;border-radius:5px;object-fit:cover}}
.err{{width:100%;padding:9px 12px;border-radius:10px;background:rgba(239,68,68,.12);border:1px solid rgba(239,68,68,.35);color:#fca5a5;font-size:12.5px;text-align:center}}
details{{width:100%;margin-top:4px;font-size:12px;color:#71717a}}
summary{{cursor:pointer;text-align:center;list-style:none}}
.key-row{{display:flex;gap:8px;margin-top:10px}}
input{{flex:1;min-height:38px;padding:0 12px;border-radius:999px;border:1px solid #26262a;background:#09090b;color:#fff;font-size:13px;outline:none}}
.go{{min-height:38px;padding:0 16px;border-radius:999px;border:0;background:#d48454;color:#000;font-weight:600;cursor:pointer}}
</style></head><body>
<div class="card">
  <img class="mascot" src="/client/mascot.jpg" alt="Swades" />
  <h1>Sign in to Swades</h1>
  <p>Your private workspace, always-on routines, and connectors.</p>
  {err_box}
  <a class="btn google" href="/swades/auth/google/start">{GOOGLE_SVG}<span>Continue with Google</span></a>
  <a class="btn" href="/swades/auth/netuark/start"><img class="nlogo" src="/client/netuark-logo.jpg" alt="NeTuArk" /><span>Continue with NeTuArk</span></a>
  <details><summary>Use access key instead</summary>
    <form class="key-row" onsubmit="event.preventDefault();const t=this.tok.value.trim();if(t)location.href='/swades/?token='+encodeURIComponent(t);">
      <input name="tok" type="password" placeholder="Access key" autocomplete="off" />
      <button class="go" type="submit">Go</button>
    </form>
  </details>
</div></body></html>"""


def _post_form(url, params):
    raw = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json", "User-Agent": "Mozilla/5.0 (compatible; SwadesAuth/1.0)"}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def _get_json(url, bearer):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {bearer}", "Accept": "application/json", "User-Agent": "Mozilla/5.0 (compatible; SwadesAuth/1.0)"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def handle_swades_auth(handler):
    parsed = urllib.parse.urlparse(handler.path)
    path = parsed.path.rstrip("/") or "/"
    qs = urllib.parse.parse_qs(parsed.query)

    if path == "/swades/login" and handler.command == "GET":
        err = (qs.get("err") or [""])[0]
        _send_html(handler, 200, _login_html(err))
        return True

    if path == "/swades/logout" and handler.command == "GET":
        _redirect(handler, "/swades/login", cookie="swades_auth=; Path=/swades; Max-Age=0; SameSite=Lax")
        return True

    if path == "/swades/auth/google/start" and handler.command == "GET":
        cid = os.environ.get("SWADES_GOOGLE_CLIENT_ID") or os.environ.get("GOOGLE_CLIENT_ID") or ""
        if not cid:
            _redirect(handler, "/swades/login?err=" + urllib.parse.quote("Google Sign-In not configured on server (set SWADES_GOOGLE_CLIENT_ID)"))
            return True
        verifier, challenge = _pkce_pair()
        redir = f"{_public_base(handler)}/swades/auth/google/callback"
        st = _save_state("google", verifier, redir)
        scopes = (os.environ.get("SWADES_GOOGLE_SCOPES") or (
            "openid email profile "
            "https://www.googleapis.com/auth/calendar "
            "https://www.googleapis.com/auth/gmail.modify "
            "https://www.googleapis.com/auth/drive.readonly"
        )).strip()
        auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
            "client_id": cid, "redirect_uri": redir, "response_type": "code",
            "scope": scopes, "state": st,
            "code_challenge": challenge, "code_challenge_method": "S256",
            "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true",
        })
        _redirect(handler, auth_url)
        return True

    if path == "/swades/auth/google/callback" and handler.command == "GET":
        if qs.get("error"):
            _redirect(handler, "/swades/login?err=" + urllib.parse.quote(qs["error"][0]))
            return True
        st = (qs.get("state") or [""])[0]
        code = (qs.get("code") or [""])[0]
        rec = _pop_state(st, "google")
        if not rec or not code:
            _redirect(handler, "/swades/login?err=invalid_oauth_state")
            return True
        cid = os.environ.get("SWADES_GOOGLE_CLIENT_ID") or os.environ.get("GOOGLE_CLIENT_ID") or ""
        csec = os.environ.get("SWADES_GOOGLE_CLIENT_SECRET") or os.environ.get("GOOGLE_CLIENT_SECRET") or ""
        try:
            tok = _post_form("https://oauth2.googleapis.com/token", {
                "client_id": cid, "client_secret": csec, "code": code,
                "code_verifier": rec["verifier"], "redirect_uri": rec["redirect_uri"],
                "grant_type": "authorization_code",
            })
            info = _get_json("https://openidconnect.googleapis.com/v1/userinfo", tok["access_token"])
            uid = sanitize_owner_id(info.get("sub") or info.get("email"), "g")
            _save_owner_notify(
                uid,
                email=info.get("email", ""),
                access_token=tok.get("access_token", ""),
                refresh_token=tok.get("refresh_token", ""),
                expires_in=tok.get("expires_in", 3600),
            )
            jwt_tok = mint_swades_jwt(uid, name=info.get("name", ""), email=info.get("email", ""), provider="google")
            g_ids = ["google_workspace"] + [f"google_{s}" for s in ("gmail", "drive", "calendar", "docs", "sheets", "slides", "tasks", "forms", "chat", "people", "meet")]
            _auto_connect_connectors(jwt_tok, g_ids, tok.get("access_token"))
            _redirect(handler, f"/swades/?token={urllib.parse.quote(jwt_tok)}", cookie="swades_auth=1; Path=/swades; Max-Age=2592000; SameSite=Lax")
        except Exception as exc:
            _redirect(handler, "/swades/login?err=" + urllib.parse.quote(f"Google login failed: {exc}"))
        return True

    if path == "/swades/auth/netuark/start" and handler.command == "GET":
        cid = os.environ.get("SWADES_NETUARK_CLIENT_ID") or "swades-agent"
        verifier, challenge = _pkce_pair()
        redir = f"{_public_base(handler)}/swades/auth/netuark/callback"
        st = _save_state("netuark", verifier, redir)
        auth_url = "https://netuark.pages.dev/oauth/authorize?" + urllib.parse.urlencode({
            "client_id": cid, "redirect_uri": redir, "response_type": "code",
            "state": st, "code_challenge": challenge, "code_challenge_method": "S256",
        })
        _redirect(handler, auth_url)
        return True

    if path == "/swades/auth/netuark/callback" and handler.command == "GET":
        if qs.get("error"):
            _redirect(handler, "/swades/login?err=" + urllib.parse.quote(qs["error"][0]))
            return True
        st = (qs.get("state") or [""])[0]
        code = (qs.get("code") or [""])[0]
        rec = _pop_state(st, "netuark")
        if not rec or not code:
            _redirect(handler, "/swades/login?err=invalid_oauth_state")
            return True
        cid = os.environ.get("SWADES_NETUARK_CLIENT_ID") or "swades-agent"
        try:
            tok = _post_form("https://netuark.pages.dev/oauth/token", {
                "client_id": cid, "code": code,
                "code_verifier": rec["verifier"], "redirect_uri": rec["redirect_uri"],
                "grant_type": "authorization_code",
            })
            raw_uid = tok.get("user_id") or tok.get("uid") or tok.get("sub") or hashlib.sha256(tok["access_token"].encode()).hexdigest()[:12]
            uid = sanitize_owner_id(raw_uid, "ntk")
            jwt_tok = mint_swades_jwt(uid, name=tok.get("username") or tok.get("name") or f"NeTuArk ({str(raw_uid)[:8]})", provider="netuark")
            _auto_connect_connectors(jwt_tok, ["netuark"], tok.get("access_token"))
            _redirect(handler, f"/swades/?token={urllib.parse.quote(jwt_tok)}", cookie="swades_auth=1; Path=/swades; Max-Age=2592000; SameSite=Lax")
        except Exception as exc:
            _redirect(handler, "/swades/login?err=" + urllib.parse.quote(f"NeTuArk login failed: {exc}"))
        return True

    return False
