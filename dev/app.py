"""Development-only entrypoint that bypasses Microsoft OAuth.

NEVER deploy this. It lives outside the ``rctab`` package so the Dockerfile
(which only copies ``rctab/``) never ships it, and it refuses to start unless
``RCTAB_DEV_AUTH_BYPASS=1`` is set.

Run with::

    RCTAB_DEV_AUTH_BYPASS=1 uvicorn dev.app:app --reload --reload-dir rctab --reload-dir dev

What it does:

* Browser pages (fake login): ``/login`` is replaced by ``/dev-login``, a page
  where you choose one of the preset users below. Choosing one stores its oid
  in the signed session cookie, as the real login does. ``/logout`` still
  works and clears the session.
* API routes (Bearer-token auth): no token is needed. The request runs as the
  preset named in the ``X-Dev-User`` header (default ``admin``). Access and
  admin checks still run against the ``user_rbac`` table.
* Function-app routes (usage/status/desired-states): the JWT check is skipped.

Each time a preset is used, its ``user_rbac`` row is upserted so its access
level matches the preset. The ``new`` preset's row is deleted instead, so it
always behaves like a first-time user.
"""

import os
from dataclasses import dataclass
from typing import Dict, Optional
from urllib.parse import urlencode, urlparse
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapimsal.types import RequiresLoginException, UserIdToken
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio.engine import AsyncConnection

from rctab import app
from rctab.crud.auth import (
    token_verified,
    user_authenticated,
    user_authenticated_no_error,
)
from rctab.crud.models import user_rbac
from rctab.db import get_async_connection
from rctab.routers.accounting.desired_states import authenticate_app
from rctab.routers.accounting.status import authenticate_status_app
from rctab.routers.accounting.usage import authenticate_usage_app

if os.environ.get("RCTAB_DEV_AUTH_BYPASS") != "1":
    raise RuntimeError(
        "dev.app bypasses authentication. Set RCTAB_DEV_AUTH_BYPASS=1 to run it."
    )


@dataclass(frozen=True)
class DevUser:
    """A preset local user."""

    key: str
    oid: UUID
    name: str
    email: str
    has_access: Optional[bool]  # None: no user_rbac row (first-time user)
    is_admin: bool
    description: str


PRESETS: Dict[str, DevUser] = {
    u.key: u
    for u in [
        DevUser(
            "admin",
            UUID("00000000-0000-0000-0000-00000000de01"),
            "Dev Admin",
            "dev-admin@example.com",
            True,
            True,
            "has access and is an admin (sees all subscriptions)",
        ),
        DevUser(
            "user",
            UUID("00000000-0000-0000-0000-00000000de02"),
            "Dev User",
            "dev-user@example.com",
            True,
            False,
            "has access, not an admin (sees only subscriptions it has a role on)",
        ),
        DevUser(
            "no-access",
            UUID("00000000-0000-0000-0000-00000000de03"),
            "Dev No-Access",
            "dev-noaccess@example.com",
            False,
            False,
            "known to RCTab but has_access is false",
        ),
        DevUser(
            "new",
            UUID("00000000-0000-0000-0000-00000000de04"),
            "Dev New",
            "dev-new@example.com",
            None,
            False,
            "first-time user with no user_rbac row (reset on every use)",
        ),
    ]
}
DEFAULT_API_USER = "admin"
SESSION_KEY = "dev_user"  # extra session data; fastapimsal keeps the oid in "user"


async def sync_rbac(conn: AsyncConnection, user: DevUser, email: str) -> None:
    """Make the user_rbac table match the preset."""
    if user.has_access is None:
        await conn.execute(user_rbac.delete().where(user_rbac.c.oid == user.oid))
        return
    values = {
        "oid": user.oid,
        "username": email,
        "has_access": user.has_access,
        "is_admin": user.is_admin,
    }
    await conn.execute(
        insert(user_rbac)
        .values(values)
        .on_conflict_do_update(index_elements=[user_rbac.c.oid], set_=values)
    )


def fake_access_token(name: str, email: str) -> str:
    """Build a fake access token. frontend.py only reads its claims, unverified."""
    return jwt.encode(
        {"name": name, "unique_name": email},
        "dev-only-secret-that-is-long-enough-for-hs256",
        algorithm="HS256",
    )


def _safe_redirect(target: Optional[str]) -> str:
    """Only follow same-site redirects."""
    if not target:
        return "/"
    parsed = urlparse(target)
    path = parsed.path or "/"
    if not path.startswith("/") or path.startswith("//"):
        return "/"
    return path + (f"?{parsed.query}" if parsed.query else "")


# --- Browser (session cookie) auth ---------------------------------------


class DevSessionUser:
    """Stand-in for fastapimsal's UserAuthenticatedToken."""

    def __init__(self, auto_error: bool) -> None:
        self.auto_error = auto_error

    async def __call__(self, request: Request) -> Optional[UserIdToken]:
        oid = request.session.get("user")
        details = request.session.get(SESSION_KEY)
        if oid and details:
            return UserIdToken(
                oid=oid,
                token={
                    "access_token": fake_access_token(
                        details["name"], details["email"]
                    )
                },
            )
        if self.auto_error:
            raise RequiresLoginException
        return None


async def dev_login_redirect(request: Request) -> RedirectResponse:
    """Replace fastapimsal's /login (which goes to Microsoft)."""
    query = urlencode({"redirect": request.query_params.get("redirect", "/")})
    return RedirectResponse(url=f"/dev-login?{query}", status_code=302)


async def dev_login(
    request: Request,
    user: Optional[str] = None,
    email: Optional[str] = None,
    redirect: Optional[str] = None,
    conn: AsyncConnection = Depends(get_async_connection),
) -> Response:
    """Pick a preset user, or log in as one with ?user=<key>."""
    if user is None:
        return HTMLResponse(_picker_page(_safe_redirect(redirect)))

    preset = PRESETS.get(user)
    if preset is None:
        raise HTTPException(status_code=400, detail=f"Unknown dev user {user!r}")

    # Optional email override, e.g. to match role assignments in your data
    user_email = email or preset.email
    await sync_rbac(conn, preset, user_email)

    request.session["user"] = str(preset.oid)
    request.session[SESSION_KEY] = {"name": preset.name, "email": user_email}
    return RedirectResponse(url=_safe_redirect(redirect), status_code=302)


def _picker_page(redirect: str) -> str:
    rows = "".join(
        f'<li><a href="/dev-login?{urlencode({"user": u.key, "redirect": redirect})}">'
        f"<b>{u.key}</b></a> &mdash; {u.email}: {u.description}</li>"
        for u in PRESETS.values()
    )
    return f"""<!DOCTYPE html>
<html><head><title>RCTab dev login</title>
<style>body{{font-family:sans-serif;max-width:46rem;margin:3rem auto;line-height:1.6}}
.warn{{background:#fff3cd;border:1px solid #e0c36c;padding:.5rem 1rem}}</style></head>
<body><h1>RCTab dev login</h1>
<p class="warn">Authentication is bypassed. This server must only run locally.</p>
<p>Log in as:</p><ul>{rows}</ul>
<p>To use a different email (e.g. one that has role assignments in your data),
add <code>&amp;email=you@yourorg.com</code> to the link.</p>
<p><a href="/logout">Log out</a></p></body></html>"""


# --- API (Bearer token) auth ---------------------------------------------


async def dev_token_verified(
    request: Request,
    conn: AsyncConnection = Depends(get_async_connection),
) -> Dict[str, str]:
    """Stand-in for fastapimsal's TokenVerifier: claims for the X-Dev-User preset."""
    key = request.headers.get("X-Dev-User", DEFAULT_API_USER)
    preset = PRESETS.get(key)
    if preset is None:
        raise HTTPException(status_code=401, detail=f"Unknown X-Dev-User {key!r}")
    await sync_rbac(conn, preset, preset.email)
    return {
        "oid": str(preset.oid),
        "preferred_username": preset.email,
        "name": preset.name,
    }


async def bypass_app_token() -> Dict[str, str]:
    """Stand-in for the function apps' JWT checks."""
    return {}


# --- Wire it up ----------------------------------------------------------

app.dependency_overrides.update(
    {
        user_authenticated: DevSessionUser(auto_error=True),
        user_authenticated_no_error: DevSessionUser(auto_error=False),
        # token_user_verified and token_admin_verified are left alone: they
        # call token_verified and then check user_rbac in the database.
        token_verified: dev_token_verified,
        authenticate_app: bypass_app_token,
        authenticate_usage_app: bypass_app_token,
        authenticate_status_app: bypass_app_token,
    }
)

app.add_api_route("/dev-login", dev_login, methods=["GET"], include_in_schema=False)
# Put /login first so it takes priority over fastapimsal's route of the same
# name and path (also used by its "login required" redirect).
app.add_api_route(
    "/login", dev_login_redirect, methods=["GET"], include_in_schema=False, name="login"
)
app.router.routes.insert(0, app.router.routes.pop())

__all__ = ["app"]
