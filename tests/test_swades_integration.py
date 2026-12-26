import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from services.swades_auth import mint_swades_jwt
from services.swades_notifier.cloudevents import build_hitl_event, build_routine_event
from services.swades_notifier.outbox import OutboxStore
from services.swades_notifier.sinks import dispatch_event
from services.swades_notifier.worker import SwadesNotifierWorker
from services.swades_proxy import SwadesRateLimiter, proxy_swades_request


class TestSwadesNotifierAndProxy(unittest.TestCase):
    def test_01_cloudevents_and_silent_suppression(self):
        sup = {"id": "r1", "source": "routine", "status": "done", "suppressed": True, "result": "ok"}
        self.assertIsNone(build_routine_event(sup))
        sil = {"id": "r2", "source": "routine", "status": "done", "suppressed": False, "result": "all good [SILENT]"}
        self.assertIsNone(build_routine_event(sil))

        ev = build_routine_event(
            {"id": "r3", "source": "routine", "status": "done", "routine_id": "rt1", "routine_name": "nightly", "workspace_id": "w1", "result": "all passed", "git_branch": "swades/auto-nightly-1"},
            workspace_name="Repo",
            public_url="https://example.trycloudflare.com",
        )
        self.assertEqual(ev["specversion"], "1.0")
        self.assertEqual(ev["source"], "swades.daemon")
        self.assertEqual(ev["type"], "swades.routine.completed")
        self.assertEqual(ev["data"]["git_branch"], "swades/auto-nightly-1")
        self.assertIn("/swades/?workspace=w1", ev["data"]["deep_link"])

        hitl = build_hitl_event({"action_id": "a1", "connector": "gmail", "tool": "send_email", "params": {"to": "x@y.com"}}, public_url="https://example.trycloudflare.com")
        self.assertEqual(hitl["type"], "swades.hitl.pending")
        self.assertEqual(hitl["subject"], "gmail:send_email")

    def test_02_outbox_atomic_claim_backoff_and_dead_letter(self):
        with tempfile.TemporaryDirectory() as td:
            store = OutboxStore(Path(td) / "outbox.db")
            ev = build_routine_event({"id": "r4", "source": "routine", "status": "error", "routine_name": "ci", "workspace_id": "w1", "result": "fail"})
            self.assertEqual(store.enqueue(ev, ["webhook:http://localhost:9/x"], now=100.0), 1)

            c1 = store.claim_due(now=100.0)
            self.assertEqual(len(c1), 1)
            # Already claimed as 'processing' -> second claim must return empty
            self.assertEqual(store.claim_due(now=100.0), [])

            row = c1[0]
            for attempt in range(4):
                st, n_att = store.mark_failed(row["id"], attempt, "timeout", now=100.0)
                self.assertEqual(st, "retry_scheduled")
                self.assertEqual(n_att, attempt + 1)
            st5, n5 = store.mark_failed(row["id"], 4, "timeout", now=100.0)
            self.assertEqual((st5, n5), ("dead_letter", 5))
            self.assertEqual(store.claim_due(now=999999.0), [])

    def test_03_sinks_smtp_webhook_exec(self):
        ev = build_routine_event({"id": "r5", "source": "routine", "status": "done", "routine_name": "morning", "workspace_id": "w1", "result": "hello"})
        sent_msgs = []

        class _MockSMTP:
            def __init__(self, host, port, timeout=15):
                self.host, self.port = host, port
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def starttls(self):
                pass
            def login(self, u, p):
                self.user = u
            def send_message(self, msg):
                sent_msgs.append(msg)

        env = {
            "SWADES_SMTP_USER": "bot@gmail.com",
            "SWADES_SMTP_APP_PASSWORD": "app-pw",
            "SWADES_NOTIFY_TO": "owner@gmail.com",
        }
        dispatch_event("gmail_smtp", ev, env=env, smtp_factory=_MockSMTP)
        self.assertEqual(len(sent_msgs), 1)
        self.assertIn("[Swades] morning done", sent_msgs[0]["Subject"])

        received = []
        class _WhHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                received.append((self.headers.get("X-Swades-Signature"), json.loads(raw)))
                self.send_response(200)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _WhHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            wh_url = f"http://127.0.0.1:{srv.server_address[1]}/hook"
            secret = "wh-sec-1"
            dispatch_event(f"webhook:{wh_url}", ev, env={"SWADES_NOTIFY_WEBHOOK_SECRET": secret})
            self.assertEqual(len(received), 1)
            sig, payload = received[0]
            expected = "sha256=" + hmac.new(secret.encode("utf-8"), json.dumps(ev).encode("utf-8"), hashlib.sha256).hexdigest()
            self.assertEqual(sig, expected)
            self.assertEqual(payload["id"], ev["id"])
        finally:
            srv.shutdown()
            srv.server_close()

        with tempfile.TemporaryDirectory() as td:
            out_f = Path(td) / "exec_out.json"
            cmd = f"{sys.executable} -c \"import sys; open(r'{out_f}','wb').write(sys.stdin.buffer.read())\""
            dispatch_event("exec_sink", ev, env={"SWADES_NOTIFY_EXEC_CMD": cmd})
            self.assertEqual(json.loads(out_f.read_text(encoding="utf-8"))["id"], ev["id"])

    def test_04_worker_poll_and_proxy_sse_cors_ratelimit(self):
        class _MockSwades(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_GET(self):
                if self.path == "/v1/workspaces":
                    body = json.dumps({"workspaces": [{"id": "w1", "name": "Dev"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("X-Got-XFF", self.headers.get("X-Forwarded-For", ""))
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/v1/workspaces/w1/runs"):
                    body = json.dumps({"runs": [{"id": "run1", "source": "routine", "status": "done", "routine_name": "sync", "workspace_id": "w1", "result": "ok"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/api/approvals":
                    body = json.dumps({"approvals": []}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/v1/runs/run1/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b"id: 1\nevent: done\ndata: {\"status\":\"done\"}\n\n")
                    self.wfile.flush()

        sw_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockSwades)
        sw_port = sw_srv.server_address[1]
        threading.Thread(target=sw_srv.serve_forever, daemon=True).start()

        limiter = SwadesRateLimiter(rpm=3)
        class _ProxyHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_OPTIONS(self):
                proxy_swades_request(self, port=sw_port, limiter=limiter)
            def do_GET(self):
                proxy_swades_request(self, port=sw_port, limiter=limiter)

        px_srv = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
        px_port = px_srv.server_address[1]
        threading.Thread(target=px_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory() as td:
                out_f = Path(td) / "worker_out.json"
                worker = SwadesNotifierWorker(
                    daemon_url=f"http://127.0.0.1:{sw_port}",
                    db_path=Path(td) / "db.sqlite",
                    env={"SWADES_NOTIFY_EXEC_CMD": f"{sys.executable} -c \"import sys; open(r'{out_f}','wb').write(sys.stdin.buffer.read())\""},
                )
                worker.poll_once()
                self.assertEqual(json.loads(out_f.read_text(encoding="utf-8"))["data"]["run_id"], "run1")

            with urllib.request.urlopen(f"http://127.0.0.1:{px_port}/swades/v1/workspaces") as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "*")
                self.assertTrue(r.headers.get("X-Got-XFF"))

            with urllib.request.urlopen(f"http://127.0.0.1:{px_port}/swades/v1/runs/run1/events") as r:
                self.assertEqual(r.headers.get("X-Accel-Buffering"), "no")
                self.assertIn("no-cache", r.headers.get("Cache-Control", ""))
                self.assertIn(b"event: done", r.read())

            # 3rd request allowed, 4th hits rate limit 429
            urllib.request.urlopen(f"http://127.0.0.1:{px_port}/swades/v1/workspaces").read()
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{px_port}/swades/v1/workspaces")
            self.assertEqual(ctx.exception.code, 429)
        finally:
            px_srv.shutdown()
            px_srv.server_close()
            sw_srv.shutdown()
            sw_srv.server_close()

    def test_05_swades_login_page_and_jwt_minting(self):
        class _AuthH(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_GET(self):
                proxy_swades_request(self, port=9)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _AuthH)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        old_sec = os.environ.get("SWADES_JWT_SECRET")
        os.environ["SWADES_JWT_SECRET"] = "test-jwt-secret-123"
        try:
            class _NoRedir(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    return None
            op = urllib.request.build_opener(_NoRedir)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                op.open(f"http://127.0.0.1:{srv.server_address[1]}/swades")
            self.assertEqual(ctx.exception.code, 302)
            self.assertEqual(ctx.exception.headers.get("Location"), "/swades/login")

            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/swades/login") as r:
                body = r.read().decode("utf-8")
                self.assertEqual(r.status, 200)
                self.assertIn("Continue with Google", body)
                self.assertIn("Continue with NeTuArk", body)
                self.assertIn("/client/netuark-logo.jpg", body)
                self.assertIn("/client/mascot.jpg", body)

            tok = mint_swades_jwt("g_alice_42")
            sys.path.insert(0, "/home/soham/Swades")
            from engine.auth import authenticate_headers
            self.assertEqual(authenticate_headers({"Authorization": f"Bearer {tok}"}), "g_alice_42")
        finally:
            if old_sec is None:
                os.environ.pop("SWADES_JWT_SECRET", None)
            else:
                os.environ["SWADES_JWT_SECRET"] = old_sec
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
