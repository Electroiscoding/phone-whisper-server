import json
import os
import time
import urllib.request

from services.swades_auth import mint_swades_jwt
from services.swades_notifier.cloudevents import build_hitl_event, build_routine_event
from services.swades_notifier.outbox import OutboxStore
from services.swades_notifier.sinks import configured_channels, dispatch_event, load_owner_notify


class SwadesNotifierWorker:
    def __init__(self, daemon_url=None, db_path=None, token=None, public_url=None, env=None):
        cfg = env if env is not None else os.environ
        self.daemon_url = (daemon_url or cfg.get("SWADES_DAEMON_URL") or "http://127.0.0.1:6081").rstrip("/")
        self.token = token if token is not None else (cfg.get("SWADES_API_TOKEN") or "")
        self.public_url = public_url if public_url is not None else (cfg.get("SWADES_PUBLIC_URL") or "")
        self.env = cfg
        self.outbox = OutboxStore(db_path or cfg.get("SWADES_NOTIFIER_DB") or "/tmp/swades_notifier_outbox.db")

    def _get(self, path, bearer=None):
        headers = {}
        tok = bearer if bearer is not None else self.token
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(f"{self.daemon_url}{path}", headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")

    def _owner_tokens(self):
        tokens = [("default", self.token)]
        jwt_sec = (self.env.get("SWADES_JWT_SECRET") or "").strip()
        engine_home = self.env.get("SWADES_ENGINE_HOME") or os.path.expanduser("~/.swades_engine")
        owners_dir = os.path.join(engine_home, "owners")
        if jwt_sec and os.path.isdir(owners_dir):
            for name in sorted(os.listdir(owners_dir)):
                if name and name != "default" and os.path.isdir(os.path.join(owners_dir, name)):
                    try:
                        tokens.append((name, mint_swades_jwt(name, secret=jwt_sec, ttl_sec=300)))
                    except Exception:
                        pass
        return tokens

    def poll_once(self):
        for owner, tok in self._owner_tokens():
            on = load_owner_notify(owner, env=self.env)
            channels = configured_channels(self.env, owner_notify=on)
            if not channels:
                continue
            try:
                wss = self._get("/v1/workspaces", bearer=tok).get("workspaces") or []
                for ws in wss:
                    wid = ws.get("id")
                    if not wid:
                        continue
                    runs = self._get(f"/v1/workspaces/{wid}/runs?limit=20", bearer=tok).get("runs") or []
                    for run in runs:
                        ev = build_routine_event(run, workspace_name=ws.get("name", ""), public_url=self.public_url)
                        if ev and self.outbox.mark_seen(ev["id"]):
                            ev["data"]["owner_id"] = owner
                            self.outbox.enqueue(ev, channels)
            except Exception:
                pass
            try:
                approvals = self._get("/api/approvals", bearer=tok).get("approvals") or []
                for ap in approvals:
                    ev = build_hitl_event(ap, public_url=self.public_url)
                    if ev and self.outbox.mark_seen(ev["id"]):
                        ev["data"]["owner_id"] = owner
                        self.outbox.enqueue(ev, channels)
            except Exception:
                pass

        for item in self.outbox.claim_due():
            try:
                dispatch_event(item["channel"], item["event"], env=self.env)
                self.outbox.mark_sent(item["id"])
            except Exception as exc:
                self.outbox.mark_failed(item["id"], item["attempts"], str(exc))

    def run_forever(self, interval=5.0):
        while True:
            self.poll_once()
            time.sleep(interval)


if __name__ == "__main__":
    SwadesNotifierWorker().run_forever(float(os.environ.get("SWADES_NOTIFIER_POLL_SEC", "5")))
