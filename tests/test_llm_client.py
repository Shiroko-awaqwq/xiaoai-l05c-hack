import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from l05c_llm_client import LLMClient, LLMHTTPError, iter_sse_json


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.server.connections += 1

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        try:
            payload = json.loads(body.decode("utf-8"))
        except ValueError:
            payload = None
        self.server.requests.append({"path": self.path, "payload": payload,
                                     "connection": self.headers.get("Connection")})
        if self.path.startswith("/error"):
            data = b'{"error":"bad"}'
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.startswith("/stream"):
            data = (
                'data: {"choices":[{"delta":{"content":"你"}}]}\n\n'
                ": keepalive comment\n\n"
                'data: not-json\n\n'
                'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8")
            ctype = "text/event-stream"
        else:
            data = json.dumps({"ok": True, "echo": payload}, ensure_ascii=False).encode("utf-8")
            ctype = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def log_message(self, fmt, *args):
        pass


class LLMClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.connections = 0
        cls.server.requests = []
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def client(self, path="/stream"):
        cfg = {"llm": {
            "base_url": f"http://127.0.0.1:{self.port}",
            "chat_path": path,
            "api_key": "test-key",
            "timeout": 5,
            "reuse_connection": True,
        }}
        return LLMClient(cfg)

    def test_sse_parser(self):
        lines = [b'data: {"a":1}\n', b'\n', b": ping\n", b"data: bad\n",
                 b'data: {"b":2}\n', b"data: [DONE]\n", b'data: {"c":3}\n']
        objs = list(iter_sse_json(lines))
        self.assertEqual(objs, [{"a": 1}, {"b": 2}])

    def test_json_and_keepalive_reuse(self):
        self.server.connections = 0
        self.server.requests.clear()
        client = self.client("/json")
        r1 = client.post_json({"n": 1})
        r2 = client.post_json({"n": 2})
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertEqual(r2["echo"], {"n": 2})
        self.assertEqual(client.connections_opened, 1)
        self.assertEqual(self.server.connections, 1)
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(self.server.requests[0]["connection"], "keep-alive")
        client.close()

    def test_stream_and_reuse(self):
        self.server.connections = 0
        self.server.requests.clear()
        client = self.client("/stream")
        for _ in range(2):
            resp = client.post_stream({"stream": True})
            try:
                objs = list(iter_sse_json(resp))
            finally:
                client.release_stream(resp, reusable=True)
            pieces = [o["choices"][0]["delta"]["content"] for o in objs]
            self.assertEqual(pieces, ["你", "好"])
        self.assertEqual(client.connections_opened, 1)
        self.assertEqual(self.server.connections, 1)
        client.close()

    def test_cancel_discards_dirty_connection(self):
        client = self.client("/stream")
        resp = client.post_stream({"stream": True})
        # Read one line only, then discard like a barge-in cancellation.
        next(iter(resp))
        client.release_stream(resp, reusable=False)
        self.assertIsNone(client._conn)
        resp2 = client.post_stream({"stream": True})
        objs = list(iter_sse_json(resp2))
        client.release_stream(resp2, reusable=True)
        self.assertEqual([o["choices"][0]["delta"]["content"] for o in objs], ["你", "好"])
        client.close()

    def test_http_error(self):
        client = self.client("/error")
        with self.assertRaises(LLMHTTPError) as cm:
            client.post_json({"x": 1})
        self.assertEqual(cm.exception.status, 400)
        client.close()


if __name__ == "__main__":
    unittest.main()
