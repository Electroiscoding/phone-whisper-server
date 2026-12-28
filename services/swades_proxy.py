import http.client
import json
import os
import select
import threading
import time
import urllib.parse

SWADES_EXACT_OR_PREFIX = (
    "/swades",
    "/v1/workspaces",
    "/v1/runs",
    "/v1/routines",
    "/v1/webhooks",
    "/api/connectors",
    "/api/approvals",
    "/client/mascot.jpg",
)


class SwadesRateLimiter:
    def __init__(self, rpm=None):
        self.rpm = int(rpm if rpm is not None else os.environ.get("SWADES_RATE_LIMIT_RPM", "120"))
        self._lock = threading.Lock()
        self._hits = {}

    def allow(self, ip, now=None):
        if self.rpm <= 0:
            return True
        ts = now if now is not None else time.time()
        cutoff = ts - 60.0
        with self._lock:
            q = [t for t in self._hits.get(ip, ()) if t > cutoff]
            if len(q) >= self.rpm:
                self._hits[ip] = q
                return False
            q.append(ts)
            self._hits[ip] = q
            return True


_LIMITER = SwadesRateLimiter()


def resolve_swades_upstream(path, query=""):
    for prefix in SWADES_EXACT_OR_PREFIX:
        if path == prefix or path.startswith(prefix + "/"):
            if prefix == "/swades":
                rest = path[len("/swades"):] or "/"
            else:
                rest = path
            return rest + (f"?{query}" if query else "")
    return None


def send_swades_cors(handler):
    allowed = [o.strip() for o in os.environ.get("SWADES_CORS_ORIGINS", "*").split(",") if o.strip()]
    origin = handler.headers.get("Origin", "") if getattr(handler, "headers", None) else ""
    if "*" in allowed or not allowed:
        allow_origin = "*"
    elif origin in allowed:
        allow_origin = origin
    else:
        allow_origin = allowed[0]
    handler.send_header("Access-Control-Allow-Origin", allow_origin)
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS, PUT, PATCH, DELETE")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Last-Event-ID, Accept, Origin, Cache-Control")
    handler.send_header("Access-Control-Expose-Headers", "*")
    handler.send_header("Access-Control-Max-Age", "86400")
    if allow_origin != "*":
        handler.send_header("Vary", "Origin")


def proxy_swades_request(handler, port=None, limiter=None):
    try:
        from services.swades_auth import handle_swades_auth
        if handle_swades_auth(handler):
            return True
    except ImportError:
        pass

    parsed = urllib.parse.urlparse(handler.path)
    qs = urllib.parse.parse_qs(parsed.query)
    if parsed.path.rstrip("/") == "/swades" and handler.command == "GET":
        cookie = handler.headers.get("Cookie") or ""
        if "token=" not in parsed.query and "swades_auth=1" not in cookie and os.environ.get("SWADES_JWT_SECRET"):
            handler.send_response(302)
            handler.send_header("Location", "/swades/login")
            handler.send_header("Content-Length", "0")
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            return True

    is_video_explainer = parsed.path.startswith("/api/ai/explainer-video")
    upstream_path = (
        parsed.path + (f"?{parsed.query}" if parsed.query else "")
        if is_video_explainer
        else resolve_swades_upstream(parsed.path, parsed.query)
    )
    if upstream_path is None:
        return False

    if handler.command == "OPTIONS":
        handler.send_response(204)
        send_swades_cors(handler)
        handler.end_headers()
        return True

    ip = (handler.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or handler.client_address[0]
    rl = limiter or _LIMITER
    has_auth = bool((handler.headers.get("Authorization") or "").startswith("Bearer "))
    if (limiter is not None or not (has_auth and handler.command == "GET")) and not rl.allow(ip):
        body = json.dumps({"error": "rate_limit_exceeded"}).encode("utf-8")
        handler.send_response(429)
        send_swades_cors(handler)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return True

    cl = int(handler.headers.get("Content-Length") or 0)
    body = handler.rfile.read(cl) if cl > 0 else None

    fwd_headers = {}
    for k, v in handler.headers.items():
        kl = k.lower()
        if kl in ("connection", "accept-encoding", "transfer-encoding"):
            continue
        fwd_headers[k] = v
    prior_xff = handler.headers.get("X-Forwarded-For", "")
    fwd_headers["X-Forwarded-For"] = f"{prior_xff}, {handler.client_address[0]}".strip(", ")
    fwd_headers["X-Forwarded-Proto"] = handler.headers.get("X-Forwarded-Proto") or "http"
    if handler.headers.get("Host"):
        fwd_headers["X-Forwarded-Host"] = handler.headers["Host"]

    default_port = os.environ.get("NTA_VIDEO_SERVICE_PORT", "8095") if is_video_explainer else os.environ.get("SWADES_PORT", "6081")
    target_port = int(port if port is not None else default_port)
    is_sse_req = "/events" in parsed.path or "text/event-stream" in (handler.headers.get("Accept") or "").lower()
    conn = http.client.HTTPConnection("127.0.0.1", target_port, timeout=None if is_sse_req else 120)
    try:
        conn.request(handler.command, upstream_path, body=body, headers=fwd_headers)
        resp = conn.getresponse()
        ct = (resp.getheader("Content-Type") or "").lower()
        is_sse = "text/event-stream" in ct

        payload = None if (is_sse or handler.command == "HEAD") else resp.read()
        handler.send_response(resp.status)
        send_swades_cors(handler)
        if parsed.path.rstrip("/") == "/swades" and "token=" in parsed.query:
            handler.send_header("Set-Cookie", "swades_auth=1; Path=/swades; Max-Age=2592000; SameSite=Lax")
        has_cl = False
        if is_sse:
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-cache, no-transform")
            handler.send_header("Connection", "close")
            handler.send_header("X-Accel-Buffering", "no")
            handler.close_connection = True
        else:
            for k, v in resp.getheaders():
                kl = k.lower()
                if kl.startswith("access-control-") or kl in ("transfer-encoding", "connection", "keep-alive", "cross-origin-resource-policy", "server", "date"):
                    continue
                if kl == "content-length" and payload is not None:
                    continue
                handler.send_header(k, v)
            if payload is not None:
                handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()

        if handler.command == "HEAD":
            return True

        if is_sse:
            def _write_chunk(data: bytes) -> None:
                if not data:
                    return
                handler.wfile.write(data)
                handler.wfile.flush()

            _write_chunk(b": connected\n\n")
            reader = resp.fp if getattr(resp, "fp", None) is not None else resp
            raw_sock = getattr(getattr(reader, "raw", None), "_sock", None)
            if raw_sock is not None:
                buf = b""
                while True:
                    readable, _, _ = select.select([raw_sock], [], [], 2.0)
                    if not readable:
                        _write_chunk(b": ping\n\n")
                        continue
                    chunk = raw_sock.recv(4096)
                    if not chunk:
                        _write_chunk(buf)
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        _write_chunk(line + b"\n")
            else:
                while True:
                    line = reader.readline()
                    if not line:
                        break
                    _write_chunk(line)
            return True
        else:
            if payload:
                handler.wfile.write(payload)
            handler.wfile.flush()
        return True
    except Exception as exc:
        err = json.dumps({"error": f"swades upstream error: {exc}"}).encode("utf-8")
        try:
            handler.send_response(502)
            send_swades_cors(handler)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(err)))
            handler.end_headers()
            handler.wfile.write(err)
        except Exception:
            pass
        return True
    finally:
        try:
            conn.close()
        except Exception:
            pass
