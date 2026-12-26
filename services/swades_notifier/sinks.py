from email.message import EmailMessage
import base64
import hashlib
import hmac
import json
import os
import shlex
import smtplib
import subprocess
import time
import urllib.parse
import urllib.request


def _owner_notify_path(owner_id, env=None):
    cfg = env if env is not None else os.environ
    eng = cfg.get("SWADES_ENGINE_HOME") or os.path.expanduser("~/.swades_engine")
    return os.path.join(eng, "owners", str(owner_id or "default"), "notify.json")


def load_owner_notify(owner_id, env=None):
    p = _owner_notify_path(owner_id, env=env)
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def configured_channels(env=None, owner_notify=None):
    cfg = env if env is not None else os.environ
    on = owner_notify or {}
    to_addr = on.get("email") or cfg.get("SWADES_NOTIFY_TO") or ""
    channels = []
    if cfg.get("RESEND_API_KEY") and to_addr:
        channels.append("resend")
    elif cfg.get("SWADES_SMTP_USER") and cfg.get("SWADES_SMTP_APP_PASSWORD") and to_addr:
        channels.append("gmail_smtp")
    elif on.get("email") and (on.get("access_token") or on.get("refresh_token")):
        channels.append("gmail_oauth")
    for raw_url in (cfg.get("SWADES_NOTIFY_WEBHOOK_URLS") or "").split(","):
        u = raw_url.strip()
        if u:
            channels.append(f"webhook:{u}")
    if (cfg.get("SWADES_NOTIFY_EXEC_CMD") or "").strip():
        channels.append("exec_sink")
    return channels


def _build_email_content(event):
    data = event.get("data") or {}
    ev_type = event.get("type") or ""
    subj = (
        f"[Swades] Approval Needed: {event.get('subject')}"
        if ev_type == "swades.hitl.pending"
        else f"[Swades] {event.get('subject')} {data.get('status') or 'completed'}"
    )
    lines = [
        data.get("summary") or subj,
        "",
        f"Event: {ev_type}",
    ]
    if data.get("workspace_name"):
        lines.append(f"Workspace: {data['workspace_name']}")
    if data.get("git_branch"):
        lines.append(f"Branch: {data['git_branch']}")
    if data.get("output_snippet"):
        lines.extend(["", "Output:", data["output_snippet"]])
    if data.get("deep_link"):
        lines.extend(["", f"Open: {data['deep_link']}"])
    return subj, "\n".join(lines)


def _fresh_google_token(owner_id, cfg):
    on = load_owner_notify(owner_id, env=cfg)
    tok = on.get("access_token") or ""
    if tok and float(on.get("expires_at") or 0) > time.time() + 60:
        return on.get("email") or "", tok
    rtok = on.get("refresh_token") or ""
    cid = cfg.get("SWADES_GOOGLE_CLIENT_ID") or cfg.get("GOOGLE_OAUTH_CLIENT_ID") or ""
    csec = cfg.get("SWADES_GOOGLE_CLIENT_SECRET") or cfg.get("GOOGLE_OAUTH_CLIENT_SECRET") or ""
    if rtok and cid and csec:
        raw = urllib.parse.urlencode({
            "client_id": cid, "client_secret": csec,
            "refresh_token": rtok, "grant_type": "refresh_token",
        }).encode("utf-8")
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=raw, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.loads(r.read().decode("utf-8") or "{}")
        if res.get("access_token"):
            on["access_token"] = res["access_token"]
            on["expires_at"] = time.time() + int(res.get("expires_in") or 3600)
            p = _owner_notify_path(owner_id, env=cfg)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(on, f)
            return on.get("email") or "", on["access_token"]
    return on.get("email") or "", tok


def dispatch_resend(event, env=None):
    cfg = env if env is not None else os.environ
    data = event.get("data") or {}
    on = load_owner_notify(data.get("owner_id"), env=cfg)
    to_addr = data.get("notify_to") or on.get("email") or cfg["SWADES_NOTIFY_TO"]
    subj, body = _build_email_content(event)
    payload = json.dumps({
        "from": cfg.get("SWADES_NOTIFY_FROM") or "Swades <onboarding@resend.dev>",
        "to": [to_addr],
        "subject": subj,
        "text": body,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={"Authorization": f"Bearer {cfg['RESEND_API_KEY']}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"resend HTTP {resp.status}")


def dispatch_gmail_oauth(event, env=None):
    cfg = env if env is not None else os.environ
    data = event.get("data") or {}
    to_addr, tok = _fresh_google_token(data.get("owner_id"), cfg)
    to_addr = data.get("notify_to") or to_addr or cfg.get("SWADES_NOTIFY_TO") or ""
    if not to_addr or not tok:
        raise RuntimeError("missing Google OAuth token or recipient email")
    subj, body = _build_email_content(event)
    msg = EmailMessage()
    msg["To"] = to_addr
    msg["Subject"] = subj
    msg.set_content(body)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii").rstrip("=")
    req = urllib.request.Request(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        data=json.dumps({"raw": raw}).encode("utf-8"),
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"gmail API HTTP {resp.status}")


def dispatch_gmail_smtp(event, env=None, smtp_factory=smtplib.SMTP):
    cfg = env if env is not None else os.environ
    host = cfg.get("SWADES_SMTP_HOST") or "smtp.gmail.com"
    port = int(cfg.get("SWADES_SMTP_PORT") or "587")
    user = cfg["SWADES_SMTP_USER"]
    password = cfg["SWADES_SMTP_APP_PASSWORD"]
    data = event.get("data") or {}
    on = load_owner_notify(data.get("owner_id"), env=cfg)
    to_addr = data.get("notify_to") or on.get("email") or cfg["SWADES_NOTIFY_TO"]

    subj, body = _build_email_content(event)
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = to_addr
    msg["Subject"] = subj
    msg.set_content(body)

    with smtp_factory(host, port, timeout=15) as server:
        server.starttls()
        server.login(user, password)
        server.send_message(msg)


def dispatch_webhook(event, url, secret=""):
    raw = json.dumps(event).encode("utf-8")
    headers = {"Content-Type": "application/cloudevents+json", "User-Agent": "swades-notifier/1.0"}
    if secret:
        sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        headers["X-Swades-Signature"] = f"sha256={sig}"
    req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"webhook HTTP {resp.status}")


def dispatch_exec(event, cmd):
    argv = shlex.split(cmd)
    subprocess.run(argv, input=json.dumps(event).encode("utf-8"), check=True, timeout=15)


def dispatch_event(channel, event, env=None, smtp_factory=smtplib.SMTP):
    cfg = env if env is not None else os.environ
    if channel == "resend":
        dispatch_resend(event, env=cfg)
    elif channel == "gmail_smtp":
        dispatch_gmail_smtp(event, env=cfg, smtp_factory=smtp_factory)
    elif channel == "gmail_oauth":
        dispatch_gmail_oauth(event, env=cfg)
    elif channel.startswith("webhook:"):
        url = channel[len("webhook:"):]
        dispatch_webhook(event, url, secret=cfg.get("SWADES_NOTIFY_WEBHOOK_SECRET") or "")
    elif channel == "exec_sink":
        dispatch_exec(event, cfg["SWADES_NOTIFY_EXEC_CMD"])
    else:
        raise ValueError(f"unknown sink channel: {channel}")
