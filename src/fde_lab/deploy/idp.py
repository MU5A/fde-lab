"""A stand-in for the customer's identity provider, where Keycloak is not running. Simulated.

It serves the three endpoints the deploy and the API use, shaped as Keycloak serves them:
discovery, the signing keys, and a password grant for the synthetic users with their synthetic
passwords. It signs RS256 tokens with the claims the Day 2 bridge checks. It is not an identity
provider: no sessions, no refresh tokens, no consent, and the password grant exists only because
a deploy's smoke test needs a token without a browser. CI runs the same deploy against real
Keycloak (the "One-command deploy" job).

    python -m fde_lab.deploy.idp --port 8180
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from ..auth.realm import API_CLIENT, REALM, password_for
from ..datagen.generate import make_users

KEY_ID = "simulated-idp-1"


class SimulatedIdp:
    def __init__(self, host: str = "127.0.0.1", port: int = 0, seed: int = 42):
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self._users = {u["username"]: u for u in make_users(seed)}
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:  # quiet: tests run many requests
                return

            def _send(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802 (the stdlib's name)
                if self.path == f"/realms/{REALM}/.well-known/openid-configuration":
                    self._send(200, idp.discovery())
                elif self.path == f"/realms/{REALM}/protocol/openid-connect/certs":
                    self._send(200, idp.jwks())
                else:
                    self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                if self.path != f"/realms/{REALM}/protocol/openid-connect/token":
                    self._send(404, {"error": "not_found"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
                status, body = idp.grant(form)
                self._send(status, body)

        self._server = ThreadingHTTPServer((host, port), Handler)
        self.host, self.port = self._server.server_address[:2]
        self._thread: threading.Thread | None = None

    @property
    def issuer(self) -> str:
        return f"http://{self.host}:{self.port}/realms/{REALM}"

    def discovery(self) -> dict:
        return {
            "issuer": self.issuer,
            "jwks_uri": f"{self.issuer}/protocol/openid-connect/certs",
            "token_endpoint": f"{self.issuer}/protocol/openid-connect/token",
        }

    def jwks(self) -> dict:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self._key.public_key()))
        return {"keys": [{**jwk, "kid": KEY_ID, "alg": "RS256", "use": "sig"}]}

    def grant(self, form: dict) -> tuple[int, dict]:
        if form.get("grant_type") != "password" or form.get("client_id") != API_CLIENT:
            return 400, {"error": "unauthorized_client"}
        user = self._users.get(form.get("username", ""))
        if user is None or form.get("password") != password_for(user["user_id"]):
            return 401, {"error": "invalid_grant"}
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "aud": API_CLIENT,
            "sub": f"simulated-{user['user_id']}",
            "iat": now,
            "exp": now + 300,
            "preferred_username": user["username"],
            "groups": list(user["groups"]),
        }
        token = jwt.encode(claims, self._key, algorithm="RS256", headers={"kid": KEY_ID})
        return 200, {"access_token": token, "token_type": "Bearer", "expires_in": 300}

    def start(self) -> SimulatedIdp:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the simulated identity provider.")
    parser.add_argument("--port", type=int, default=8180)
    args = parser.parse_args()
    idp = SimulatedIdp(port=args.port)
    print(f"simulated identity provider, issuer {idp.issuer}", flush=True)
    idp._server.serve_forever()


if __name__ == "__main__":
    main()
