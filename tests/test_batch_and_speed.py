import base64
import json
import threading
import urllib.error
import urllib.request

import gateway


def _start_test_server():
    server = gateway.ThreadedHTTPServer(("127.0.0.1", 0), gateway.MultiModalGatewayHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


def test_handler_socket_and_buffer_settings():
    assert gateway.MultiModalGatewayHandler.disable_nagle_algorithm is True
    assert gateway.MultiModalGatewayHandler.rbufsize == 65536
    assert gateway.MAX_BATCH_PAYLOAD_BYTES == 50 * 1024 * 1024
    assert isinstance(gateway._model_invocation_semaphore, threading.Semaphore)


def test_batch_payload_too_large_returns_413(monkeypatch):
    monkeypatch.setattr(gateway, "MAX_BATCH_PAYLOAD_BYTES", 100)
    server, port = _start_test_server()
    try:
        data = b"x" * 200
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/compress?batch=true",
            data=data,
            headers={"Content-Type": "application/octet-stream"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=5)
            assert False, "Expected 413"
        except urllib.error.HTTPError as e:
            assert e.code == 413
            body = json.loads(e.read().decode("utf-8"))
            assert body["error"] == "Payload Too Large"
            assert body["max_bytes"] == 100
    finally:
        server.shutdown()
        server.server_close()


def test_batch_compress_and_decompress_multipart():
    server, port = _start_test_server()
    try:
        boundary = "----TestBoundary123"
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="files"; filename="a.txt"\r\n'
            "Content-Type: text/plain\r\n\r\n"
            "hello world from file a\r\n"
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="files"; filename="b.txt"\r\n'
            "Content-Type: text/plain\r\n\r\n"
            "hello world from file b\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/compress?batch=true",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            items = json.loads(resp.read().decode("utf-8"))
            assert len(items) == 2
            assert items[0]["filename"] == "a.txt"
            assert items[1]["filename"] == "b.txt"
            assert items[0]["status"] == "success"
            assert items[1]["status"] == "success"

        # Now batch decompress the two compressed payloads
        c0 = base64.b64decode(items[0]["compressed_base64"])
        c1 = base64.b64decode(items[1]["compressed_base64"])
        d_body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="files"; filename="a.zst"\r\n'
            "Content-Type: application/zstd\r\n\r\n"
        ).encode("utf-8") + c0 + (
            f"\r\n--{boundary}\r\n"
            'Content-Disposition: form-data; name="files"; filename="b.zst"\r\n'
            "Content-Type: application/zstd\r\n\r\n"
        ).encode("utf-8") + c1 + f"\r\n--{boundary}--\r\n".encode("utf-8")

        d_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/decompress?batch=true",
            data=d_body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with urllib.request.urlopen(d_req, timeout=10) as d_resp:
            assert d_resp.status == 200
            d_items = json.loads(d_resp.read().decode("utf-8"))
            assert len(d_items) == 2
            assert base64.b64decode(d_items[0]["decompressed_base64"]) == b"hello world from file a"
            assert base64.b64decode(d_items[1]["decompressed_base64"]) == b"hello world from file b"
    finally:
        server.shutdown()
        server.server_close()
