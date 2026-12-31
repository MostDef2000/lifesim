"""#488 demo-entry test IdP — a minimal loopback OIDC provider.

Test-only helper for the demo test world (scripts/prepare_test_world.py).
It is a real OIDC authorization-code + PKCE provider compatible with the
app's own validation (backend/app/api/oidc.py):

  GET  /.well-known/openid-configuration  discovery (exact issuer match)
  GET  /authorize                         login page: pick alice or bob
  GET  /approve                           normal-link approval -> 302 callback
  POST /token                             code + PKCE exchange, RS256 id_token
  GET  /jwks                              runtime public key (kid)

Design constraints:
- loopback only (127.0.0.1), never bind a public interface;
- the RS256 signing key is generated per run in memory — never committed;
- no cookie injection, no bypass of the app's OIDC/session validation: the
  browser follows the ordinary /auth/login -> provider -> /auth/callback flow;
- two identities only (alice, bob) with stable `sub` values so relogins map
  to the same JIT user row.

Run standalone:  python scripts/test_idp.py [--port 0]  (prints JSON, serves)
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

# Test-only loopback credentials: the IdP binds 127.0.0.1 only, runs only for
# the env-gated demo/test tooling, and never touches production config. The
# client secret below is a fixed test fixture value (not a real credential).
IDENTITIES = {
    "alice": {
        "sub": "test-idp-alice",
        "email": "alice@demo.test",
        "preferred_username": "alice",
        "name": "Алиса",
    },
    "bob": {
        "sub": "test-idp-bob",
        "email": "bob@demo.test",
        "preferred_username": "bob",
        "name": "Боб",
    },
}
KID = "lifesim-488-test-key"
ID_TOKEN_TTL_S = 3600
DEFAULT_CLIENT_ID = "lifesim-demo-test"
DEFAULT_CLIENT_SECRET = "lifesim-demo-test-secret"
DEFAULT_REQUIRED_GROUP = "lifesim"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64u_int(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return _b64url(raw)


def _generate_key():
    """Runtime 2048-bit RSA key (cryptography is a project dependency)."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(private_key) -> dict:
    pub = private_key.public_key().public_numbers()
    return {
        "kty": "RSA",
        "kid": KID,
        "use": "sig",
        "alg": "RS256",
        "n": _b64u_int(pub.n),
        "e": _b64u_int(pub.e),
    }


def _pkce_s256(verifier: str) -> str:
    return _b64url(hashlib.sha256(verifier.encode()).digest())


class _State:
    def __init__(self, idp: "TestIdp") -> None:
        self.idp = idp
        self.lock = threading.Lock()
        self.transactions: dict[str, dict] = {}
        self.codes: dict[str, dict] = {}


def _login_page(txn_id: str) -> str:
    links = "".join(
        f'<li><a class="idp-identity" href="/approve?txn={txn_id}&amp;identity={ident}">'
        f'{html.escape(info["name"])} ({ident})</a></li>'
        for ident, info in IDENTITIES.items()
    )
    return (
        "<!doctype html>\n"
        '<html lang="ru">\n'
        '<head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Тестовый вход — ВЛ1: Рейнеке</title></head>\n"
        "<body>\n"
        "<h1>Тестовый провайдер входа</h1>\n"
        "<p>Выберите игрока демо-мира:</p>\n"
        f"<ul>{links}</ul>\n"
        "</body>\n"
        "</html>"
    )


def _error_page(message: str) -> str:
    return (
        "<!doctype html>\n"
        '<html lang="ru"><head><meta charset="utf-8">'
        "<title>Ошибка входа</title></head>\n"
        f"<body><p role=\"alert\">{html.escape(message)}</p>"
        '<p><a href="/">На главную</a></p></body></html>'
    )


def _make_handler(idp: "TestIdp", state: _State):
    class Handler(BaseHTTPRequestHandler):
        server_version = "LifesimTestIdp/1.0"

        def log_message(self, fmt, *args):  # keep test output quiet
            return

        # ---------- response helpers ----------

        def _send(self, status: int, body: bytes, content_type: str,
                  headers: dict | None = None):
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json(self, status: int, payload: dict):
            self._send(status, json.dumps(payload).encode("utf-8"),
                       "application/json")

        def _html(self, status: int, markup: str):
            self._send(status, markup.encode("utf-8"),
                       "text/html; charset=utf-8")

        def _redirect(self, location: str):
            self._send(302, b"", "text/plain", {"location": location})

        # ---------- GET endpoints ----------

        def do_GET(self):
            parsed = urlsplit(self.path)
            params = dict(parse_qsl(parsed.query, keep_blank_values=True))
            if parsed.path == "/.well-known/openid-configuration":
                return self._json(200, idp.discovery_document())
            if parsed.path == "/jwks":
                return self._json(200, {"keys": [idp.jwk]})
            if parsed.path == "/authorize":
                return self._authorize(params)
            if parsed.path == "/approve":
                return self._approve(params)
            if parsed.path == "/health":
                return self._json(200, {"status": "ok"})
            return self._html(404, _error_page("not found"))

        def _authorize(self, params: dict):
            if params.get("response_type") != "code":
                return self._html(400, _error_page("response_type must be code"))
            if params.get("client_id") != idp.client_id:
                return self._html(400, _error_page("unknown client_id"))
            redirect_uri = params.get("redirect_uri", "")
            if redirect_uri != idp.callback_url:
                return self._html(400, _error_page("redirect_uri mismatch"))
            challenge = params.get("code_challenge", "")
            if not challenge or params.get("code_challenge_method") != "S256":
                return self._html(400, _error_page("PKCE S256 required"))
            state_value = params.get("state", "")
            nonce = params.get("nonce", "")
            if not state_value or not nonce:
                return self._html(400, _error_page("state and nonce required"))
            txn_id = secrets.token_urlsafe(24)
            with state.lock:
                state.transactions[txn_id] = {
                    "redirect_uri": redirect_uri,
                    "client_id": params["client_id"],
                    "state": state_value,
                    "nonce": nonce,
                    "code_challenge": challenge,
                    "created": time.time(),
                }
            return self._html(200, _login_page(txn_id))

        def _approve(self, params: dict):
            txn_id = params.get("txn", "")
            identity = params.get("identity", "")
            with state.lock:
                txn = state.transactions.pop(txn_id, None)
            if txn is None:
                return self._html(400, _error_page("unknown or used transaction"))
            if identity not in IDENTITIES:
                return self._html(400, _error_page("unknown identity"))
            if time.time() - txn["created"] > 300:
                return self._html(400, _error_page("transaction expired"))
            code = secrets.token_urlsafe(24)
            with state.lock:
                state.codes[code] = {
                    "txn": txn,
                    "identity": identity,
                    "used": False,
                    "created": time.time(),
                }
            query = urlencode({"code": code, "state": txn["state"]})
            return self._redirect(f"{txn['redirect_uri']}?{query}")

        # ---------- POST /token ----------

        def do_POST(self):
            parsed = urlsplit(self.path)
            if parsed.path != "/token":
                return self._json(404, {"error": "not_found"})
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                form = dict(parse_qsl(raw.decode("utf-8"), keep_blank_values=True))
            except UnicodeDecodeError:
                return self._json(400, {"error": "invalid_request"})
            if form.get("grant_type") != "authorization_code":
                return self._json(400, {"error": "unsupported_grant_type"})
            if form.get("client_id") != idp.client_id:
                return self._json(401, {"error": "invalid_client"})
            if form.get("client_secret") != idp.client_secret:
                return self._json(401, {"error": "invalid_client"})
            code = form.get("code", "")
            with state.lock:
                entry = state.codes.get(code)
                if entry is None or entry["used"]:
                    return self._json(400, {"error": "invalid_grant"})
                entry["used"] = True
            txn = entry["txn"]
            if form.get("redirect_uri") != txn["redirect_uri"]:
                return self._json(400, {"error": "invalid_grant"})
            verifier = form.get("code_verifier", "")
            if not verifier or _pkce_s256(verifier) != txn["code_challenge"]:
                return self._json(400, {"error": "invalid_grant"})
            if time.time() - entry["created"] > 300:
                return self._json(400, {"error": "invalid_grant"})
            id_token = idp.mint_id_token(
                identity=entry["identity"], nonce=txn["nonce"],
            )
            return self._json(200, {
                "access_token": secrets.token_urlsafe(24),
                "token_type": "Bearer",
                "expires_in": ID_TOKEN_TTL_S,
                "id_token": id_token,
            })

    return Handler


class TestIdp:
    """Loopback OIDC provider for the #488 demo test world."""

    def __init__(
        self,
        *,
        client_id: str = DEFAULT_CLIENT_ID,
        client_secret: str = DEFAULT_CLIENT_SECRET,
        callback_url: str,
        required_group: str = DEFAULT_REQUIRED_GROUP,
        port: int = 0,
        private_key=None,
    ) -> None:
        if not callback_url.startswith(("http://127.0.0.1:", "http://localhost:")):
            raise ValueError("test IdP refuses non-loopback callback_url")
        self.client_id = client_id
        self.client_secret = client_secret
        self.callback_url = callback_url
        self.required_group = required_group
        self.private_key = private_key or _generate_key()
        self.jwk = _jwk(self.private_key)
        self._state = _State(self)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = int(port)
        self.issuer = ""
        self.approve_log: list[str] = []

    def discovery_document(self) -> dict:
        base = self.issuer
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/authorize",
            "token_endpoint": f"{base}/token",
            "jwks_uri": f"{base}/jwks",
            "response_types_supported": ["code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
        }

    def start(self) -> "TestIdp":
        if self._server is not None:
            return self
        handler = _make_handler(self, self._state)
        server = ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        server.daemon_threads = True
        self.port = server.server_address[1]
        self.issuer = f"http://127.0.0.1:{self.port}"
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name="lifesim-488-test-idp",
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    def mint_id_token(self, *, identity: str, nonce: str) -> str:
        import jwt

        info = IDENTITIES[identity]
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "aud": self.client_id,
            "azp": self.client_id,
            "sub": info["sub"],
            "iat": now,
            "exp": now + ID_TOKEN_TTL_S,
            "nonce": nonce,
            "email": info["email"],
            "preferred_username": info["preferred_username"],
            "name": info["name"],
            "groups": [self.required_group],
        }
        return jwt.encode(
            claims, self.private_key, algorithm="RS256",
            headers={"kid": KID},
        )


def _loopback_port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="#488 loopback test OIDC IdP")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--callback-url", default="http://127.0.0.1:8000/auth/callback")
    args = parser.parse_args(argv)
    if args.port != 0 and not _loopback_port_available(args.port):
        print(json.dumps({"error": "port unavailable"}))
        return 2
    idp = TestIdp(callback_url=args.callback_url, port=args.port)
    idp.start()
    print(json.dumps({
        "issuer": idp.issuer,
        "client_id": idp.client_id,
        "required_group": idp.required_group,
        "identities": sorted(IDENTITIES),
    }), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        idp.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
