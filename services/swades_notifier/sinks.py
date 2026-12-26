from email.message import EmailMessage
import hashlib
import hmac
import json
import os
import shlex
import smtplib
import subprocess
import urllib.request


def configured_channels(env=None):
    cfg = env if env is not None else os.environ
    channels = []
    if cfg.get("SWADES_SMTP_USER") and cfg.get("SWADES_SMTP_APP_PASSWORD") and cfg.get("SWADES_NOTIFY_TO"):
        channels.append("gmail_smtp")
    for raw_url in (cfg.get("SWADES_NOTIFY_WEBHOOK_URLS") or "").split(","):
        u = raw_url.strip()
        if u:
            channels.append(f"webhook:{u}")
    if (cfg.get("SWADES_NOTIFY_EXEC_CMD") or "").strip():
        channels.append("exec_sink")
    return channels


def dispatch_gmail_smtp(event, env=None, smtp_factory=smtplib.SMTP):
    cfg = env if env is not None else os.environ
    host = cfg.get("SWADES_SMTP_HOST") or "smtp.gmail.com"
    port = int(cfg.get("SWADES_SMTP_PORT") or "587")
    user = cfg["SWADES_SMTP_USER"]
    password = cfg["SWADES_SMTP_APP_PASSWORD"]
    to_addr = cfg["SWADES_NOTIFY_TO"]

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

    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = to_addr
    msg["Subject"] = subj
    msg.set_content("\n".join(lines))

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
    if channel == "gmail_smtp":
        dispatch_gmail_smtp(event, env=cfg, smtp_factory=smtp_factory)
    elif channel.startswith("webhook:"):
        url = channel[len("webhook:"):]
        dispatch_webhook(event, url, secret=cfg.get("SWADES_NOTIFY_WEBHOOK_SECRET") or "")
    elif channel == "exec_sink":
        dispatch_exec(event, cfg["SWADES_NOTIFY_EXEC_CMD"])
    else:
        raise ValueError(f"unknown sink channel: {channel}")
