"""Shared fixtures for the ``pai edh`` tests.

- ``edh_certs``: throwaway certificates made with ``openssl`` at test time (skipped without ``openssl``; no
  private key is committed): an EDH-like default certificate (self-signed, placeholder name, no
  subjectAltName), a test CA with a server certificate for 127.0.0.1, and an unrelated CA.
- ``edh_server`` / ``edh_ca_server``: a programmable EDH stand-in on 127.0.0.1 over TLS that records every
  request it receives (``stub.route(...)``, ``stub.requests``).
- ``edh_settings``, ``edh_store``, ``edh_client``: settings pinned to ``edh_server``, an environment-only token
  store with a fake token, and a client with renewal off and no retry delay.

Every test runs hermetically (autouse ``_hermetic``): ``PAI_EDH_*`` and proxy variables are cleared, the
state directory is a temporary one, the system settings layer (``/etc/pai/config.json``) is out of reach, and AWS
sessions and the OS keychain are unavailable unless a test installs stubs. Nothing here talks to AWS, a real keychain or a real EDH.
"""

from __future__ import annotations

import json
import os
import shutil
import ssl
import subprocess
import threading
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

from pai.edh import client as edh_client_module
from pai.edh import credentials, pricing, tls
from pai.edh.config import EdhSettings

TEST_USER = "jdoe"
TEST_CLUSTER = "edh-test1"
TEST_TOKEN = "edh_" + ("TESTTOKEN" * 6)[:48]
OTHER_TOKEN = "edh_" + ("OTHERTOKN" * 6)[:48]
ZERO_UUID = "00000000-0000-0000-0000-000000000000"
FIXTURES = Path(__file__).parent / "fixtures"


# ----------------------------------------------------------------------------------------------- certificates

def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=60)


def _config(path: Path, common_name: str, extensions: str) -> Path:
    # The subject lives in the config file: LibreSSL (macOS /usr/bin/openssl) ignores -subj with prompt = no.
    path.write_text(f"[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = {common_name}\n[ext]\n{extensions}")
    return path


def _self_signed(d: Path, name: str, common_name: str, extensions: str) -> tuple:
    cfg = _config(d / f"{name}.cnf", common_name, extensions)
    _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", str(d / f"{name}.key"), "-out", str(d / f"{name}.pem"), "-days", "2", "-sha256",
             "-config", str(cfg), "-extensions", "ext")
    return d / f"{name}.pem", d / f"{name}.key"


@dataclass
class Certs:
    default_cert: Path
    default_key: Path
    ca_cert: Path
    server_cert: Path
    server_key: Path
    other_ca_cert: Path

    @property
    def default_pin(self) -> str:
        return tls.pin_from_pem(self.default_cert.read_text())

    @property
    def server_pin(self) -> str:
        return tls.pin_from_pem(self.server_cert.read_text())


@pytest.fixture(scope="session")
def edh_certs(tmp_path_factory) -> Certs:
    if not shutil.which("openssl"):
        pytest.skip("openssl is not installed; TLS tests need it to make throwaway certificates")
    d = tmp_path_factory.mktemp("edh-certs")
    ca_ext = ("basicConstraints = critical, CA:TRUE\nkeyUsage = critical, keyCertSign, cRLSign, digitalSignature\n"
              "subjectKeyIdentifier = hash\n")
    default_cert, default_key = _self_signed(d, "default", tls.PLACEHOLDER_COMMON_NAME, ca_ext)
    ca_cert, ca_key = _self_signed(d, "ca", "pai edh test CA", ca_ext)
    other_ca, _ = _self_signed(d, "other-ca", "unrelated test CA", ca_ext)
    req_cfg = _config(d / "server.cnf", "127.0.0.1", "")
    _openssl("req", "-new", "-newkey", "rsa:2048", "-nodes",
             "-keyout", str(d / "server.key"), "-out", str(d / "server.csr"), "-config", str(req_cfg))
    ext = d / "server.ext"
    ext.write_text("subjectAltName = IP:127.0.0.1\nbasicConstraints = CA:FALSE\n"
                   "keyUsage = critical, digitalSignature\nextendedKeyUsage = serverAuth\n"
                   "authorityKeyIdentifier = keyid, issuer\nsubjectKeyIdentifier = hash\n")
    _openssl("x509", "-req", "-in", str(d / "server.csr"), "-CA", str(ca_cert), "-CAkey", str(ca_key),
             "-set_serial", "4242", "-out", str(d / "server.pem"), "-days", "2", "-sha256", "-extfile", str(ext))
    return Certs(default_cert, default_key, ca_cert, d / "server.pem", d / "server.key", other_ca)


# ----------------------------------------------------------------------------------------------- EDH stub

@dataclass
class Recorded:
    method: str
    path: str
    query: dict
    headers: dict  # lower-case names
    body: bytes

    @property
    def form(self) -> dict:
        return {k: v[0] for k, v in urllib.parse.parse_qs(self.body.decode()).items()}

    @property
    def json(self) -> Any:
        return json.loads(self.body or b"null")


@dataclass
class Reply:
    status: int = 200
    body: Any = None
    content_type: str = "application/json"
    headers: dict = field(default_factory=dict)


def envelope(message: Any = None, success: bool = True) -> dict:
    return {"success": success, "message": message}


class EdhStub:
    """EDH stand-in. Unknown paths answer like EDH: plain-text ``Not Found`` with 404."""

    def __init__(self, cert: Path, key: Path):
        self.routes: dict = {}
        self.requests: list = []
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        self._server = _TlsServer(("127.0.0.1", 0), _Handler, context, self)
        self.port = self._server.server_address[1]
        self.url = f"https://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                                        daemon=True)
        self._thread.start()

    def route(self, method: str, path: str, status: int = 200, body: Any = None,
              content_type: str = "application/json", handler: Callable | None = None, **headers) -> None:
        """Register an answer. ``handler(recorded) -> Reply`` computes it per request; a list of Replies is
        served in order (the last one repeats)."""
        self.routes[(method.upper(), path)] = handler or Reply(status, body, content_type, headers)

    def ok(self, method: str, path: str, message: Any = None) -> None:
        self.route(method, path, body=envelope(message))

    def answer(self, recorded: Recorded) -> Reply:
        route = self.routes.get((recorded.method, recorded.path))
        if route is None:
            return Reply(404, "Not Found", "text/html; charset=utf-8")
        if isinstance(route, list):
            return route.pop(0) if len(route) > 1 else route[0]
        return route(recorded) if callable(route) else route

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _TlsServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler, context, stub):
        self.context, self.stub = context, stub
        super().__init__(address, handler)

    def get_request(self):
        sock, address = self.socket.accept()
        sock.settimeout(5)
        return self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), address

    def handle_error(self, request, client_address):
        pass  # clients that refuse the certificate abort the handshake on purpose


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        path, _, query = self.path.partition("?")
        recorded = Recorded(self.command, path, {k: v[0] for k, v in urllib.parse.parse_qs(query).items()},
                            {k.lower(): v for k, v in self.headers.items()}, body)
        self.server.stub.requests.append(recorded)
        reply = self.server.stub.answer(recorded)
        if isinstance(reply.body, (bytes, bytearray)):
            data = bytes(reply.body)
        elif "json" in reply.content_type:
            data = json.dumps(reply.body).encode()
        else:
            data = str(reply.body if reply.body is not None else "").encode()
        self.send_response(reply.status)
        self.send_header("Content-Type", reply.content_type)
        self.send_header("Content-Length", str(len(data)))
        for name, value in reply.headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _handle


@pytest.fixture
def edh_server(edh_certs):
    stub = EdhStub(edh_certs.default_cert, edh_certs.default_key)
    yield stub
    stub.close()


@pytest.fixture
def edh_ca_server(edh_certs):
    stub = EdhStub(edh_certs.server_cert, edh_certs.server_key)
    yield stub
    stub.close()


# ----------------------------------------------------------------------------------------------- settings

def make_settings(endpoint: str | None = None, **overrides) -> EdhSettings:
    values = dict(cluster_id=TEST_CLUSTER, endpoint=endpoint, user=TEST_USER, region="eu-west-1")
    values.update(overrides)
    return EdhSettings(**values)


@pytest.fixture
def edh_kit():
    """Helpers for tests, without importing this conftest by module name."""
    from types import SimpleNamespace

    return SimpleNamespace(Reply=Reply, envelope=envelope, make_settings=make_settings, Recorded=Recorded,
                           USER=TEST_USER, CLUSTER=TEST_CLUSTER, TOKEN=TEST_TOKEN, OTHER_TOKEN=OTHER_TOKEN,
                           ZERO_UUID=ZERO_UUID, FIXTURES=FIXTURES)


@pytest.fixture
def edh_settings(edh_server, edh_certs) -> EdhSettings:
    return make_settings(edh_server.url, tls_pin_sha256=edh_certs.default_pin)


@pytest.fixture
def edh_store(edh_settings):
    return credentials.TokenStore(edh_settings, layers=("env",),
                                  environ={"PAI_EDH_TOKEN": TEST_TOKEN, "PAI_EDH_USER": TEST_USER})


@pytest.fixture
def edh_client(edh_settings, edh_store):
    return edh_client_module.EdhClient(edh_settings, edh_store, auto_renew=False, sleep=lambda seconds: None)


# ----------------------------------------------------------------------------------------------- isolation

def _no_aws(*args, **kwargs):
    raise ImportError("AWS is not available in unit tests; install a stub session")


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith("PAI_EDH_") or name.lower() in ("https_proxy", "http_proxy", "all_proxy", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PAI_EDH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / ".config"))
    monkeypatch.setattr(credentials, "_aws_session", _no_aws)
    monkeypatch.setattr(tls, "_aws_session", _no_aws)
    monkeypatch.setattr(pricing, "aws_session", lambda *args, **kwargs: None)  # no Price List calls
    monkeypatch.setattr(credentials, "_platform", lambda: "unit-test")
    from pai.edh import config as edh_config

    monkeypatch.setattr(edh_config, "SYSTEM_CONFIG_PATH", str(tmp_path / "no-system-layer" / "config.json"))
    yield
