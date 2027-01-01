"""A small sign-in provider that can be told to answer wrongly."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

SECRET = "a/secret:with+signs"
GOOD, OTHER = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))


class _Idp(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, body, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        idp = self.server
        if self.path == "/app/.well-known/openid-configuration":
            self.answer({"issuer": idp.issuer, "authorization_endpoint": idp.base + "/authorize",
                         "token_endpoint": idp.base + "/token", "jwks_uri": idp.base + "/keys", **idp.about})
        elif self.path == "/keys":
            key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(GOOD.public_key()))
            self.answer({"keys": [{**key, "kid": "one", "use": "sig", "alg": "RS256"}] if idp.has_key else []})
        elif self.path.startswith("/authorize?"):
            # Lets everyone in at once, for tests with a browser
            asked = {name: value[0] for name, value in parse_qs(urlsplit(self.path).query).items()}
            code = secrets.token_hex(8)
            idp.codes[code] = asked
            self.send_response(302)
            self.send_header("Location", asked["redirect_uri"] + "?" + urlencode({"state": asked["state"], "code": code}))
            self.end_headers()
        else:
            self.answer({}, 404)

    def do_POST(self):
        idp = self.server
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        who = base64.b64decode(self.headers.get("Authorization", "Basic ").split(" ")[1]).decode().partition(":")
        if idp.refusal:
            return self.answer(*idp.refusal)
        if (unquote(who[0]), unquote(who[2])) != ("calendars", SECRET):
            return self.answer({"error": "invalid_client"}, 401)
        asked = idp.codes.pop(form["code"], None)  # each code works once
        proof = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        if not asked or asked["code_challenge"] != proof or asked["redirect_uri"] != form["redirect_uri"]:
            return self.answer({"error": "invalid_grant"}, 400)
        now = int(time.time())
        claims = {"iss": idp.issuer, "aud": "calendars", "sub": idp.subject, "nonce": asked["nonce"], "iat": now,
                  "exp": now + 300, "preferred_username": idp.username, "name": "Robin Reed", **idp.claims}
        claims = {name: value for name, value in claims.items() if value is not None}
        self.answer({"access_token": "x", "token_type": "Bearer", "id_token": idp.sign(claims)})


def start_idp(test: unittest.TestCase) -> Any:
    """One that runs until the test ends. Change its attributes to change its answers."""
    idp: Any = ThreadingTCPServer(("127.0.0.1", 0), _Idp)
    idp.base = f"http://localhost:{idp.server_address[1]}"
    idp.issuer = idp.base + "/app"
    idp.about, idp.claims, idp.codes = {}, {}, {}
    idp.refusal = None
    idp.has_key, idp.subject, idp.username = True, "person-1", "robin"
    idp.sign = lambda claims: jwt.encode(claims, GOOD, "RS256", {"kid": "one"})
    threading.Thread(target=idp.serve_forever, daemon=True).start()
    test.addCleanup(idp.server_close)
    test.addCleanup(idp.shutdown)
    return idp
