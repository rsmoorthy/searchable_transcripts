"""Google Sign-In (OAuth 2.0 / OIDC) and strict 3-role RBAC (admin, curator, reader)."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import settings
from app.db import db_session, utc_now

SESSION_COOKIE = "mt_session"
STATE_COOKIE = "mt_oauth_state"
SESSION_MAX_AGE = 14 * 24 * 3600  # 14 days
STATE_MAX_AGE = 600  # 10 minutes

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

ROLE_LEVELS = {
    "none": 0,
    "reader": 1,
    "curator": 2,
    "admin": 3,
}


@dataclass
class CurrentUser:
    email: str
    name: str
    picture: str
    role: str  # 'admin' | 'curator' | 'reader' | 'none'

    @property
    def is_authorized(self) -> bool:
        return ROLE_LEVELS.get(self.role, 0) >= ROLE_LEVELS["reader"]

    @property
    def is_curator(self) -> bool:
        return ROLE_LEVELS.get(self.role, 0) >= ROLE_LEVELS["curator"]

    @property
    def is_admin(self) -> bool:
        return ROLE_LEVELS.get(self.role, 0) >= ROLE_LEVELS["admin"]


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.session_secret, salt="mt-auth-v1")


def sign_session(email: str) -> str:
    return _serializer().dumps({"email": email.lower()})


def read_session(cookie_val: str | None) -> str | None:
    if not cookie_val:
        return None
    try:
        data = _serializer().loads(cookie_val, max_age=SESSION_MAX_AGE)
        email = data.get("email")
        return str(email).lower() if email else None
    except (BadSignature, SignatureExpired):
        return None


def set_session_cookie(response: Response, email: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE,
        value=sign_session(email),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=settings.is_https,
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE, samesite="lax")


def create_oauth_login_url(response: Response) -> str:
    if not settings.google_oauth_client_id or not settings.google_oauth_client_secret:
        raise HTTPException(
            status_code=503,
            detail="Google Sign-In is not configured. Set GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET.",
        )
    state = secrets.token_urlsafe(24)
    signed_state = _serializer().dumps({"state": state})
    response.set_cookie(
        key=STATE_COOKIE,
        value=signed_state,
        max_age=STATE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=settings.is_https,
    )
    params = {
        "client_id": settings.google_oauth_client_id,
        "redirect_uri": f"{settings.app_base_url}/auth/callback",
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def verify_oauth_state(request: Request, returned_state: str) -> bool:
    cookie = request.cookies.get(STATE_COOKIE)
    if not cookie or not returned_state:
        return False
    try:
        data = _serializer().loads(cookie, max_age=STATE_MAX_AGE)
        return secrets.compare_digest(str(data.get("state", "")), returned_state)
    except (BadSignature, SignatureExpired):
        return False


async def exchange_google_code(code: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=15.0) as client:
        tok_resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.google_oauth_client_id,
                "client_secret": settings.google_oauth_client_secret,
                "redirect_uri": f"{settings.app_base_url}/auth/callback",
                "grant_type": "authorization_code",
            },
        )
        if tok_resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Google token exchange failed")
        access_token = tok_resp.json().get("access_token")
        if not access_token:
            raise HTTPException(status_code=400, detail="No access token returned by Google")

        ui_resp = await client.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if ui_resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Failed to fetch Google user profile")
        return ui_resp.json()


def upsert_google_user(userinfo: dict[str, Any]) -> CurrentUser:
    email = str(userinfo.get("email", "")).strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="Google account did not provide an email")
    name = str(userinfo.get("name", "")).strip()
    picture = str(userinfo.get("picture", "")).strip()
    sub = str(userinfo.get("sub", "")).strip()
    now = utc_now()

    with db_session() as conn:
        existing = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if existing:
            role = existing["role"]
            if email in settings.bootstrap_admin_emails and role != "admin":
                role = "admin"
            conn.execute(
                """
                UPDATE users SET google_sub = ?, name = ?, picture = ?, role = ?, last_login_at = ?
                WHERE email = ?
                """,
                (sub, name or existing["name"], picture or existing["picture"], role, now, email),
            )
        else:
            role = "admin" if email in settings.bootstrap_admin_emails else "none"
            conn.execute(
                """
                INSERT INTO users (email, google_sub, name, picture, role, created_at, last_login_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (email, sub, name, picture, role, now, now),
            )
    return CurrentUser(email=email, name=name, picture=picture, role=role)


def get_optional_user(request: Request) -> CurrentUser | None:
    email = read_session(request.cookies.get(SESSION_COOKIE))
    if not email and settings.dev_auth_bypass_email:
        email = settings.dev_auth_bypass_email
        now = utc_now()
        with db_session() as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if not row:
                role = "admin" if email in settings.bootstrap_admin_emails else "none"
                conn.execute(
                    "INSERT INTO users (email, name, role, created_at, last_login_at) VALUES (?, ?, ?, ?, ?)",
                    (email, "Dev User", role, now, now),
                )
    if not email:
        return None

    with db_session() as conn:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not row:
        return None
    return CurrentUser(
        email=row["email"],
        name=row["name"] or row["email"],
        picture=row["picture"] or "",
        role=row["role"],
    )


def require_authenticated(user: CurrentUser | None = Depends(get_optional_user)) -> CurrentUser:
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def _require_min_role(min_role: str):
    min_level = ROLE_LEVELS[min_role]

    def _dep(user: CurrentUser = Depends(require_authenticated)) -> CurrentUser:
        if ROLE_LEVELS.get(user.role, 0) < min_level:
            if user.role == "none":
                raise HTTPException(
                    status_code=403,
                    detail="Restricted access: no role has been assigned to your account.",
                )
            raise HTTPException(
                status_code=403,
                detail=f"Requires {min_role} role or higher.",
            )
        return user

    return _dep


require_reader = _require_min_role("reader")
require_curator = _require_min_role("curator")
require_admin = _require_min_role("admin")
