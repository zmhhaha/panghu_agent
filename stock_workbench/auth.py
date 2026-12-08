"""Issuer/subject ownership and exact-origin CSRF checks."""
import hashlib
import hmac
from urllib.parse import urlsplit

from fastapi import HTTPException, Request


def csrf_token(settings, owner):
    return hmac.new(settings.csrf_secret.encode(), ("stock-csrf:" + owner).encode(), hashlib.sha256).hexdigest()


def authenticate(request: Request):
    settings = request.app.state.settings
    authorization = request.headers.get("authorization", "")
    token = authorization[7:] if authorization.startswith("Bearer ") else ""
    if settings.auth_mode == "local":
        if request.client and request.client.host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
            raise HTTPException(403, detail={"code": "local_access_only"})
        if request.url.hostname not in {urlsplit(o).hostname for o in settings.allowed_origins}:
            raise HTTPException(403, detail={"code": "untrusted_host"})
        if not token or not hmac.compare_digest(token, settings.local_token):
            raise HTTPException(401, detail={"code": "authentication_required"})
        owner = hashlib.sha256(b"stock:local:personal").hexdigest()
    else:
        try:
            import jwt
            client = request.app.state.jwks_client
            key = client.get_signing_key_from_jwt(token).key
            claims = jwt.decode(token, key, algorithms=["RS256"], audience=settings.oidc_audience,
                                issuer=settings.oidc_issuer,
                                options={"require": ["exp", "iat", "iss", "sub", "aud"]}, leeway=15)
            if not isinstance(claims["sub"], str) or not claims["sub"]:
                raise ValueError("Missing subject")
            owner = hashlib.sha256((claims["iss"] + "\0" + claims["sub"]).encode()).hexdigest()
        except Exception:
            raise HTTPException(401, detail={"code": "authentication_required"}) from None
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        if request.headers.get("origin") not in settings.allowed_origins:
            raise HTTPException(403, detail={"code": "origin_rejected"})
        supplied = request.headers.get("x-csrf-token", "")
        if not hmac.compare_digest(supplied, csrf_token(settings, owner)):
            raise HTTPException(403, detail={"code": "csrf_rejected"})
    return owner
