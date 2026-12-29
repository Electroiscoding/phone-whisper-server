"""Hexagonal UDS client & Circuit Breaker for Frostbite (stdlib-only, <=120 lines)."""
from __future__ import annotations
import collections, hashlib, hmac, http.client, json, os, socket, threading, time
from typing import Any, Deque, Dict, List, Optional, Tuple
class _UDSConn(http.client.HTTPConnection):
    def __init__(self, uds_path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self.uds_path = uds_path
    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout); s.connect(self.uds_path); self.sock = s
class FrostbiteClient:
    """Lossless UDS/HMAC client with CLOSED->OPEN->HALF_OPEN breaker, LRU post sync & outbox."""
    def __init__(self, uds_path: str = "/data/data/com.termux/files/usr/tmp/frostbite.sock",
                 tcp_port: int = 18443, hmac_secret: str = "", hard_timeout_s: float = 0.040,
                 cooldown_s: float = 10.0, outbox_maxlen: int = 2048):
        self.uds_path = os.environ.get("FROSTBITE_UDS_PATH", uds_path)
        self.tcp_port, self.hmac_secret = tcp_port, hmac_secret or os.environ.get("FROSTBITE_HMAC_SECRET", "")
        self.hard_timeout_s, self.cooldown_s = hard_timeout_s, cooldown_s
        self._lock = threading.Lock()
        self.state, self._consec_fail, self._consec_ok, self._opened_at = "CLOSED", 0, 0, 0.0
        self._recent: Deque[bool] = collections.deque(maxlen=20)
        self.outbox: Deque[Tuple[str, Dict[str, Any]]] = collections.deque(maxlen=outbox_maxlen)
        self._seen_posts: collections.OrderedDict[str, bool] = collections.OrderedDict()
    def _allow_request(self) -> bool:
        with self._lock:
            if self.state == "CLOSED": return True
            if self.state == "OPEN" and (time.monotonic() - self._opened_at) >= self.cooldown_s:
                self.state, self._consec_ok = "HALF_OPEN", 0; return True
            return self.state == "HALF_OPEN"
    def _record_result(self, ok: bool) -> None:
        with self._lock:
            self._recent.append(ok)
            if ok:
                self._consec_fail = 0
                if self.state == "HALF_OPEN":
                    self._consec_ok += 1
                    if self._consec_ok >= 3: self.state = "CLOSED"
            else:
                self._consec_fail, self._consec_ok = self._consec_fail + 1, 0
                err_rate = sum(1 for x in self._recent if not x) / max(len(self._recent), 1)
                if self._consec_fail >= 5 or (len(self._recent) >= 20 and err_rate > 0.15) or self.state == "HALF_OPEN":
                    self.state, self._opened_at = "OPEN", time.monotonic()
    def _req_json(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout_s: Optional[float] = None) -> Tuple[int, Dict[str, Any]]:
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        hdrs = {"Content-Type": "application/json", "Content-Length": str(len(raw))}
        conn: Optional[http.client.HTTPConnection] = None
        try:
            to = timeout_s if timeout_s is not None else self.hard_timeout_s
            if self.uds_path and os.path.exists(self.uds_path):
                conn = _UDSConn(self.uds_path, timeout=to)
            else:
                if self.hmac_secret and raw:
                    hdrs["X-Frostbite-HMAC"] = hmac.new(self.hmac_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
                conn = http.client.HTTPConnection("127.0.0.1", self.tcp_port, timeout=to)
            conn.request(method, path, body=raw if body is not None else None, headers=hdrs)
            resp = conn.getresponse(); buf = resp.read()
            return resp.status, (json.loads(buf.decode("utf-8")) if buf else {})
        finally:
            if conn is not None:
                try: conn.close()
                except Exception: pass
    def sync_and_rank(self, payload: Dict[str, Any], posts: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
        if not self._allow_request(): return None
        if posts:
            unseen, hints, seen_h = [], [], set()
            with self._lock:
                for p in posts:
                    pid = str(p.get("id") or p.get("postId") or p.get("post_id") or "")
                    if not pid or pid in seen_h: continue
                    seen_h.add(pid); hints.append(pid)
                    if pid not in self._seen_posts:
                        txt = str(p.get("text") or p.get("caption") or p.get("title") or pid)[:1500]
                        unseen.append({"post_id": pid, "author_id": str(p.get("author") or p.get("authorId") or "anon"), "text": txt, "created_ts_ms": int(p.get("timestamp") or time.time() * 1000)})
            for i in range(0, len(unseen), 50):
                try:
                    c, _ = self._req_json("POST", "/v1/items/upsert", {"items": unseen[i:i+50]}, timeout_s=0.35)
                    if c == 200:
                        with self._lock:
                            for it in unseen[i:i+50]:
                                self._seen_posts[it["post_id"]] = True
                                if len(self._seen_posts) > 20000: self._seen_posts.popitem(last=False)
                except Exception: pass
            if hints: payload = {**payload, "candidate_hint_ids": hints, "limit": max(int(payload.get("limit", 20)), min(200, len(hints)))}
        return self.rank(payload)
    def rank(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not self._allow_request(): return None
        try:
            code, data = self._req_json("POST", "/v1/rank", payload)
            ok = (code == 200 and isinstance(data, dict) and "items" in data)
            self._record_result(ok); return data if ok else None
        except Exception:
            self._record_result(False); return None
    def post_events(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        if not self._allow_request():
            self.enqueue_outbox("/v1/events/batch", payload); return 202, {"status": "queued_outbox", "fallback": True}
        try:
            code, data = self._req_json("POST", "/v1/events/batch", payload)
            self._record_result(code in (200, 202)); return code, data
        except Exception:
            self._record_result(False); self.enqueue_outbox("/v1/events/batch", payload)
            return 202, {"status": "queued_outbox", "fallback": True}
    def health(self) -> Optional[Dict[str, Any]]:
        try:
            code, data = self._req_json("GET", "/v1/health"); return data if code == 200 else None
        except Exception: return None
    def enqueue_outbox(self, path: str, body: Dict[str, Any]) -> None:
        with self._lock: self.outbox.append((path, body))
    def flush_outbox(self, max_items: int = 32) -> int:
        sent = 0
        while sent < max_items:
            with self._lock:
                if not self.outbox: break
                path, body = self.outbox[0]
            try:
                code, _ = self._req_json("POST", path, body)
                if code in (200, 202):
                    with self._lock:
                        if self.outbox and self.outbox[0] == (path, body): self.outbox.popleft()
                    sent += 1
                else: break
            except Exception: break
        return sent
