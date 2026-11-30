"""Localhost HTTPS mock provider for CLI scenarios.

Serves canned GitHub/Gitea/GitLab JSON from a fixture tree on a private
loopback port with the fixed certificate in scenarios/tls/.
A GET /some/path serves <fixtures>/some/path.json; anything else is the
GitHub-shaped 404. Hosted by run.py for scenarios with mock fixtures.
"""
from contextlib import contextmanager
import http.server
import json
import socket
import socketserver
import ssl
import threading
import urllib.parse
from pathlib import Path

TLS = Path(__file__).resolve().parent / "tls"
FIXTURE_ADDRESS = b"127.0.0.1:18081"
BUILT_INS = {"codeberg.org", "api.github.com", "gitlab.com"}


# Synthetic streaming routes (download-group scenarios): the bytes are
# generated, so multi-MB bodies cost the repo nothing.
STREAM_TOTAL = 2_000_000
STREAM_SEED = b"ape-get chunked download fixture\n"
ABORT_TOTAL = 2_000_000
ABORT_SENT = 500_000


def stream_bytes(n):
    return (STREAM_SEED * (n // len(STREAM_SEED) + 1))[:n]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        # Built-in misses are independent of any colliding custom API route.
        if self.headers.get("Host", "").split(":", 1)[0] in BUILT_INS:
            self._not_found()
            return
        fixtures = self.server.fixtures
        path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
        if path == "/stream/big":
            self._serve_chunked(stream_bytes(STREAM_TOTAL))
            return
        if path == "/stream/aborted":
            self._serve_aborted(ABORT_TOTAL, ABORT_SENT)
            return
        if path == "/redir/to-asset":
            self.send_response(302)
            self.send_header("Location",
                             "/redir/authenticated/assets/tool.AppImage")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.startswith("/redir/authenticated/"):
            if self.headers.get("Authorization") is None:
                self._serve(json.dumps({"message": "Unauthorized"}).encode(),
                            401, "application/json")
                return
            rest = path[len("/redir/authenticated/"):]
            cand = (fixtures / rest).resolve()
            if str(cand).startswith(str(fixtures)) and cand.is_file():
                self._serve(cand.read_bytes(), 200,
                            "application/octet-stream")
            else:
                self._serve(json.dumps({"message": "Not Found"}).encode(),
                            404, "application/json")
            return
        if path.startswith("/trunc/") and path.endswith("/releases"):
            # valid JSON body under a Content-Length that never arrives:
            # strict framing must call the truncation out (install group
            # truncated-release)
            body = json.dumps([{"id": 9, "tag_name": "1.0.0",
                                "draft": False, "prerelease": False,
                                "assets": [{
                                    "name": "tool-1.0.0.AppImage",
                                    "browser_download_url":
                                        "https://127.0.0.1:18081/assets/"
                                        "tool-1.0.0.AppImage"}]}]).encode()
            body = self._fixture_urls(body)
            self.protocol_version = "HTTP/1.1"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body) + 1000))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            return
        body, code = None, 404
        base = fixtures / path.lstrip("/")
        # raw assets: an exact fixture file (e.g. a fake .AppImage) is
        # served byte-for-byte; API paths fall back to <path>.json
        for cand, ctype in (
            (base, "application/octet-stream"),
            (fixtures / (path.lstrip("/") + ".json"), "application/json"),
            (base.with_suffix(".json"), "application/json"),
        ):
            if cand.is_file() and str(cand.resolve()).startswith(str(fixtures)):
                body, code = cand.read_bytes(), 200
                if ctype == "application/json":
                    body = self._fixture_urls(body)
                self._serve(body, code, ctype)
                return
        self._not_found()

    def _fixture_urls(self, body):
        return body.replace(FIXTURE_ADDRESS, f"127.0.0.1:{self.server.server_port}".encode())

    def _not_found(self):
        self._serve(json.dumps({"message": "Not Found"}).encode(), 404,
                    "application/json")

    def _serve(self, body, code, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_chunked(self, body):
        # chunked transfer encoding: no Content-Length, exercising the
        # streaming decoder on the client
        self.protocol_version = "HTTP/1.1"
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for i in range(0, len(body), 65536):
            part = body[i:i + 65536]
            self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
        self.wfile.write(b"0\r\n\r\n")
        self.close_connection = True

    def _serve_aborted(self, announced, sent):
        # close the connection mid-body (after `sent` of `announced`
        # bytes): exercises the client's mid-transfer failure path
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(announced))
        self.end_headers()
        self.wfile.write(stream_bytes(sent))
        self.wfile.flush()
        self.close_connection = True

    def log_message(self, *a):    # keep scenario stderr clean
        pass


class FixtureConnection(socketserver.BaseRequestHandler):
    def handle(self):
        # On fan-out tests only, speak CONNECT and then TLS on the same socket.
        # Every response is synthetic; this handler never opens an upstream socket.
        self.request.settimeout(10)
        try:
            if self.server.mode != "1" and self.request.recv(1, socket.MSG_PEEK) == b"C":
                if not self._connect():
                    return
            with self.server.tls.wrap_socket(self.request, server_side=True) as conn:
                Handler(conn, self.client_address, self.server)
        except (ssl.SSLError, ConnectionError, TimeoutError):
            pass  # Some fixture cases deliberately abort connections.

    def _connect(self):
        with self.request.makefile("rb", buffering=0) as request:
            line = request.readline(4096).split()
            if len(line) != 3 or line[0] != b"CONNECT":
                return False
            for _ in range(16):
                if request.readline(4096) == b"\r\n":
                    break
            else:
                return False
        authority = line[1].decode("ascii")
        allowed = {f"127.0.0.1:{self.server.server_port}"}
        if self.server.mode == "fanout-empty":
            allowed.update(f"{host}:443" for host in BUILT_INS)
        status = b"200 Connection Established" if authority in allowed else b"502 Bad Gateway"
        self.request.sendall(b"HTTP/1.1 " + status + b"\r\n\r\n")
        return authority in allowed


@contextmanager
def serve_mock(fixtures: Path, mode: str):
    """Bind the fixture socket before the scenario starts its CLI process."""
    if mode not in ("1", "fanout-error", "fanout-empty"):
        raise ValueError(f"unknown mock mode for {fixtures.name}: {mode}")
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(TLS / "cert.pem", TLS / "key.pem")
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FixtureConnection)
    except OSError as exc:
        raise RuntimeError(f"could not start HTTPS mock for {fixtures.name}: {exc}") from exc

    with server:
        server.tls, server.fixtures, server.mode = ctx, fixtures.resolve(), mode
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02},
                                  daemon=True)
        worker.start()
        try:
            yield f"127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()
