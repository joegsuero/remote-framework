"""Keys, tokens and a fake identity provider for the bearer tests (ADR-051).

Real keys made once per run; the provider is a JWKS fetch that counts how
often it is asked and can be taken down.
"""
import json
import time

import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import RSAAlgorithm

ISSUER = 'https://idp.example'
AUDIENCE = 'tienda'
URL = 'https://idp.example/.well-known/jwks.json'
SECRET = 'un-secreto-compartido-de-32-bytes!!'

RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
NEW_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())


def jwk(private, kid, algorithm=RSAAlgorithm):
    entry = json.loads(algorithm.to_jwk(private.public_key()))
    entry.update(kid=kid, use='sig')
    return entry


def token(private=RSA_KEY, kid='k1', alg='RS256', **claims):
    now = int(time.time())
    body = {'iss': ISSUER, 'aud': AUDIENCE, 'sub': 'ana', 'exp': now + 300, 'iat': now}
    body.update(claims)
    body = {name: value for name, value in body.items() if value is not None}
    headers = {'kid': kid} if kid is not None else {}
    return jwt.encode(body, private, algorithm=alg, headers=headers)


class Provider:
    """A JWKS endpoint: what it serves, and how many times it was asked."""

    def __init__(self, *entries):
        self.entries = list(entries)
        self.fetches = 0
        self.down = False

    def __call__(self, url, timeout):
        assert url == URL
        self.fetches += 1
        if self.down:
            raise OSError('connection refused')
        return json.dumps({'keys': self.entries}).encode()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now
