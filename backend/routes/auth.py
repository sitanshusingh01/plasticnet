"""Environment-configured admin authentication using signed bearer tokens."""

import base64
import hashlib
import hmac
import json
import os
import time

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

router = APIRouter()
bearer = HTTPBearer(auto_error=False)
TOKEN_TTL_SECONDS = 8 * 60 * 60


class LoginRequest(BaseModel):
    email: str
    password: str


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _secret() -> bytes:
    secret = os.getenv("JWT_SECRET_KEY", "")
    if len(secret) < 32:
        raise HTTPException(status_code=503, detail="Admin authentication is not configured securely.")
    return secret.encode("utf-8")


def _make_token(username: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps({
        "sub": username,
        "iat": int(time.time()),
        "exp": int(time.time()) + TOKEN_TTL_SECONDS,
        "role": "admin",
    }, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = hmac.new(_secret(), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64(signature)}"


def get_current_admin(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Admin sign-in required.")
    try:
        header, payload, signature = credentials.credentials.split(".")
        signing_input = f"{header}.{payload}".encode("ascii")
        expected = _b64(hmac.new(_secret(), signing_input, hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            raise ValueError("Invalid signature")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if claims.get("role") != "admin" or int(claims.get("exp", 0)) <= int(time.time()):
            raise ValueError("Expired or invalid token")
        return {"username": claims["sub"], "role": "admin"}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="Your admin session is invalid or expired. Sign in again.")


@router.post("/auth/login")
def admin_login(body: LoginRequest):
    username = os.getenv("ADMIN_USERNAME", "")
    password = os.getenv("ADMIN_PASSWORD", "")
    if not username or not password:
        raise HTTPException(status_code=503, detail="Admin credentials have not been configured.")
    _secret()  # fail closed if JWT signing secret is missing or weak
    valid_user = hmac.compare_digest(body.email.strip(), username)
    valid_password = hmac.compare_digest(body.password, password)
    if not (valid_user and valid_password):
        raise HTTPException(status_code=401, detail="Incorrect admin username or password.")
    return {
        "token": _make_token(username),
        "tokenType": "bearer",
        "expiresIn": TOKEN_TTL_SECONDS,
        "user": {"name": "PlasticNet Administrator", "role": "Administrator", "email": username, "initials": "PA"},
    }


@router.get("/auth/me")
def admin_me(admin=Depends(get_current_admin)):
    return {"user": {"name": "PlasticNet Administrator", "role": "Administrator", "email": admin["username"]}}
