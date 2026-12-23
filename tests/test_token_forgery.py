"""A caller changes their own token to become staff: this server must not accept it.

The verifier under test is the one the server builds (``server._build_token_verifier``) with its real signature check;
only the public key set and the session check are served locally. The session check says yes to everything here, so each
refusal comes from the token itself. The untouched token passes.
"""

from __future__ import annotations

import base64
import json
import os
import time

import pytest
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

os.environ.setdefault("ENABLE_AUTH", "false")
os.environ.setdefault("JOBMOJITO_OPENAPI_URL", "http://127.0.0.1:1/unreachable")

KID = "forgery-kid"
REAL = ec.generate_private_key(ec.SECP256R1())
MINE = ec.generate_private_key(ec.SECP256R1())
PEM = REAL.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _public_jwk(key) -> dict:
    n = key.public_key().public_numbers()
    return {"kty": "EC", "crv": "P-256", "x": _b64(n.x.to_bytes(32, "big")), "y": _b64(n.y.to_bytes(32, "big"))}


def _body(claims: dict, header: dict) -> str:
    return f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"


def _es256(claims: dict, key=REAL, **header) -> str:
    body = _body(claims, {"alg": "ES256", "typ": "JWT", "kid": KID, **header})
    r, s = decode_dss_signature(key.sign(body.encode(), ec.ECDSA(hashes.SHA256())))
    return f"{body}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def _hs256(claims: dict, secret: bytes) -> str:
    body = _body(claims, {"alg": "HS256", "typ": "JWT", "kid": KID})
    mac = hmac.HMAC(secret, hashes.SHA256())
    mac.update(body.encode())
    return f"{body}.{_b64(mac.finalize())}"


@pytest.fixture
def verifier(monkeypatch):
    import server

    built = server._build_token_verifier()
    assert built is not None, "the session check is off: the server would use another verifier than production"

    async def keys():
        return {"keys": [{**_public_jwk(REAL), "kid": KID, "alg": "ES256", "use": "sig"}]}

    async def live(token, access):
        return True

    monkeypatch.setattr(built, "_fetch_jwks", keys)
    monkeypatch.setattr(built, "_session_is_live", live)
    return built


def _user(verifier, **over) -> dict:
    return {
        "sub": "u", "role": "authenticated", "aud": "authenticated", "iss": verifier.issuer,
        "exp": int(time.time()) + 3600, "app_metadata": {"type": "user", "merchant_id": "a"},
        "user_metadata": {"type": "admin"}, **over,
    }


ADMIN = {"app_metadata": {"type": "admin", "merchant_id": "b"}}
FORGED = {
    "the original signature kept": lambda c, o: f"{_body(c, {'alg': 'ES256', 'typ': 'JWT', 'kid': KID})}.{o.split('.')[2]}",
    "the signature removed": lambda c, o: f"{_body(c, {'alg': 'ES256', 'typ': 'JWT', 'kid': KID})}.",
    "alg none": lambda c, o: f"{_body(c, {'alg': 'none', 'typ': 'JWT'})}.",
    "HS256 with the public key as the secret": lambda c, o: _hs256(c, PEM),
    "HS256 with a guessed secret": lambda c, o: _hs256(c, b"super-secret-jwt-token-with-at-least-32-characters-long"),
    "own key under our key id": lambda c, o: _es256(c, MINE),
    "own key inside the token": lambda c, o: _es256(c, MINE, jwk=_public_jwk(MINE)),
}


@pytest.mark.asyncio
async def test_the_untouched_token_is_accepted_and_says_user(verifier):
    access = await verifier.verify_token(_es256(_user(verifier)))
    assert access is not None
    assert access.claims["app_metadata"]["type"] == "user"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", FORGED)
async def test_a_changed_token_is_refused(verifier, how):
    original = _es256(_user(verifier))
    assert await verifier.verify_token(original) is not None
    assert await verifier.verify_token(FORGED[how](_user(verifier, **ADMIN), original)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "over",
    [
        {"exp": int(time.time()) - 60},
        {"iss": "https://another-project.supabase.co/auth/v1"},
        # a candidate's interview token is signed with a key of the same set: the audience keeps it out
        {"role": "interview", "aud": "interview", "app_metadata": {"profile_interview_id": "c", "merchant_id": "a"}},
    ],
    ids=["expired", "another project", "a candidate's interview token"],
)
async def test_a_signed_token_that_is_not_for_this_server_is_refused(verifier, over):
    assert await verifier.verify_token(_es256(_user(verifier, **over))) is None
