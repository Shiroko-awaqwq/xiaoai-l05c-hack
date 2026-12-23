"""Minimal keep-alive HTTP/SSE client for OpenAI-compatible LLM endpoints.

urllib opens a fresh TCP/TLS connection for every request.  For a voice
assistant that sends one request per turn, reusing the TLS connection and
parsing SSE incrementally removes avoidable connection setup latency without
adding a third-party dependency.  Proxy settings are read from llm.proxy or
the same environment/system proxy lookup urllib uses.
"""
from __future__ import annotations

import http.client
import json
import ssl
import time
import urllib.parse
import urllib.request


class LLMHTTPError(RuntimeError):
    def __init__(self, status, body=""):
        self.status = int(status)
        self.body = (body or "")[:500]
        super().__init__(f"LLM HTTP {self.status}: {self.body[:160]}")


def iter_sse_json(resp):
    """Yield JSON objects from an OpenAI-style text/event-stream response."""
    for raw_line in resp:
        if isinstance(raw_line, bytes):
            line = raw_line.decode("utf-8", "replace")
        else:
            line = str(raw_line)
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        if data == "[DONE]":
            break
        try:
            obj = json.loads(data)
        except ValueError:
            # Some compatible endpoints emit keep-alive comments or partial
            # non-JSON lines; ignore them rather than aborting the stream.
            continue
        yield obj


class LLMClient:
    """Connection-reusing client for a single chat/completions endpoint."""

    def __init__(self, cfg):
        llm = cfg.get("llm") or {}
        base = (llm.get("base_url") or "https://api.deepseek.com").rstrip("/")
        path = llm.get("chat_path") or "/chat/completions"
        if not path.startswith("/"):
            path = "/" + path
        self.url = base + path
        self.timeout = float(llm.get("timeout", 30) or 30)
        self.reuse = bool(llm.get("reuse_connection", True))
        self.proxy = (llm.get("proxy") or "").strip()
        self.headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if llm.get("api_key"):
            self.headers["Authorization"] = "Bearer " + str(llm["api_key"])
        parsed = urllib.parse.urlsplit(self.url)
        self.scheme = parsed.scheme.lower()
        self.host = parsed.hostname or ""
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.path = parsed.path or "/"
        if parsed.query:
            self.path += "?" + parsed.query
        self._conn = None
        self._conn_key = None
        self.connections_opened = 0

    def _proxy_url(self):
        if self.host in ("127.0.0.1", "localhost", "::1"):
            return ""  # local Ollama / llama.cpp / LM Studio must bypass system proxy
        if self.proxy:
            return self.proxy
        try:
            proxies = urllib.request.getproxies()
        except Exception:
            proxies = {}
        if self.scheme == "https":
            return proxies.get("https") or proxies.get("all") or ""
        return proxies.get("http") or proxies.get("all") or ""

    def _make_conn(self, timeout):
        proxy = self._proxy_url()
        if proxy:
            p = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
            phost = p.hostname or ""
            pport = p.port or (443 if p.scheme == "https" else 80)
            proxy_headers = {}
            if p.username:
                import base64
                raw = f"{urllib.parse.unquote(p.username)}:{urllib.parse.unquote(p.password or '')}"
                proxy_headers["Proxy-Authorization"] = "Basic " + base64.b64encode(
                    raw.encode("utf-8")).decode("ascii")
            if self.scheme == "https":
                conn = http.client.HTTPSConnection(
                    phost, pport, timeout=timeout, context=ssl.create_default_context())
                conn.set_tunnel(self.host, self.port, headers=proxy_headers)
                return conn
            # Plain HTTP through an HTTP proxy: send absolute-form request URI.
            conn = http.client.HTTPConnection(phost, pport, timeout=timeout)
            return conn
        if self.scheme == "https":
            return http.client.HTTPSConnection(
                self.host, self.port, timeout=timeout, context=ssl.create_default_context())
        if self.scheme == "http":
            return http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        raise RuntimeError(f"unsupported LLM URL scheme: {self.scheme}")

    def _get_conn(self, timeout):
        proxy = self._proxy_url()
        key = (self.scheme, self.host, self.port, proxy, timeout)
        if self.reuse and self._conn is not None and self._conn_key == key:
            return self._conn
        self.close()
        self._conn = self._make_conn(timeout)
        self._conn_key = key
        self.connections_opened += 1
        return self._conn

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
        self._conn = None
        self._conn_key = None

    def _request(self, payload, timeout=None, accept=None):
        timeout = float(timeout or self.timeout)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_err = None
        for attempt in range(2):
            conn = self._get_conn(timeout)
            headers = dict(self.headers)
            if accept:
                headers["Accept"] = accept
            headers["Connection"] = "keep-alive"
            default_port = 443 if self.scheme == "https" else 80
            headers.setdefault("Host", self.host if self.port == default_port else f"{self.host}:{self.port}")
            request_path = self.path
            if self._proxy_url() and self.scheme == "http":
                # HTTP proxy without CONNECT expects absolute-form URI.
                p = urllib.parse.urlsplit(self._proxy_url() if "://" in self._proxy_url()
                                          else "http://" + self._proxy_url())
                # _get_conn already created HTTPConnection to proxy; absolute path is required.
                request_path = self.url
            try:
                conn.request("POST", request_path, body=body, headers=headers)
                resp = conn.getresponse()
                if resp.status >= 400:
                    err_body = ""
                    try:
                        err_body = resp.read().decode("utf-8", "replace")
                    except Exception:
                        pass
                    self._release_response(resp)
                    raise LLMHTTPError(resp.status, err_body)
                return resp
            except LLMHTTPError:
                raise
            except (OSError, http.client.HTTPException) as e:
                last_err = e
                self.close()
                if attempt == 0:
                    time.sleep(0.15)
                    continue
                raise
        raise last_err

    def _release_response(self, resp):
        will_close = False
        try:
            will_close = bool(resp.will_close)
        except Exception:
            pass
        try:
            resp.close()
        except Exception:
            pass
        if will_close or not self.reuse:
            self.close()

    def post_json(self, payload, timeout=None):
        resp = self._request(payload, timeout=timeout, accept="application/json")
        try:
            raw = resp.read()
        finally:
            self._release_response(resp)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8", "replace"))

    def post_stream(self, payload, timeout=None):
        resp = self._request(payload, timeout=timeout, accept="text/event-stream")
        return resp

    def release_stream(self, resp, reusable=True):
        if not reusable:
            try:
                resp.close()
            except Exception:
                pass
            self.close()
            return
        self._release_response(resp)

    def discard(self):
        self.close()
