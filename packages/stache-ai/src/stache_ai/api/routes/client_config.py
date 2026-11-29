"""Client discovery: GET /api/client-config.

Native clients (the Android app) fetch this before signing in, so the user only
enters a server URL and the client learns how to authenticate and which optional
features the server has. It must therefore be:

- unauthenticated (serverless routes it with ``Authorizer: NONE``),
- cheap: it reads settings only and never initializes the RAG pipeline or any
  provider (a cold Lambda must not pay provider init for it), and
- secret-free: everything returned is public client configuration, the same
  kind of values the web app ships in its bundle and /config.json.
"""

import logging
from importlib.metadata import PackageNotFoundError, version

from fastapi import APIRouter, HTTPException, Response

from stache_ai.config import settings

logger = logging.getLogger(__name__)

router = APIRouter()

#: Bump only on incompatible changes; clients refuse schemas newer than they know.
SCHEMA_VERSION = 1

#: Fixed redirect URIs for native clients; the Cognito app client must list them.
NATIVE_REDIRECT_URI = "stache://auth"
NATIVE_LOGOUT_URI = "stache://logout"


def _server_version() -> str | None:
    try:
        return version("stache-ai")
    except PackageNotFoundError:
        return None


def _clean(value: str | None) -> str | None:
    """Blank strings are unset: advertise null, never ""."""
    if isinstance(value, str):
        value = value.strip()
    return value or None


def _cognito_domain() -> str | None:
    domain = _clean(settings.client_cognito_domain) or ""
    return _clean(domain.removeprefix("https://").removeprefix("http://").rstrip("/"))


def _auth_provider() -> str:
    explicit = _clean(settings.client_auth_provider)
    if explicit:
        return explicit.lower()
    if _cognito_domain() and _clean(settings.client_cognito_client_id):
        return "cognito"
    return "none"


class MisconfiguredClientAuth(Exception):
    """Cognito is selected but its domain or client id is missing."""


def build_client_config() -> dict:
    provider = _auth_provider()
    auth: dict = {"provider": provider}
    if provider == "cognito":
        domain = _cognito_domain()
        client_id = _clean(settings.client_cognito_client_id)
        if not domain or not client_id:
            # Advertising a login that cannot work is worse than no answer:
            # the client would open a broken Hosted UI. Fail loudly instead.
            raise MisconfiguredClientAuth(
                "CLIENT_AUTH_PROVIDER=cognito but CLIENT_COGNITO_DOMAIN/"
                "CLIENT_COGNITO_CLIENT_ID are not both set")
        auth["cognito"] = {
            "domain": domain,
            "client_id": client_id,
            "region": settings.aws_region,
            "scopes": settings.client_cognito_scopes.split(),
            "redirect_uri": NATIVE_REDIRECT_URI,
            "logout_uri": NATIVE_LOGOUT_URI,
        }

    return {
        "schema": SCHEMA_VERSION,
        "name": _clean(settings.client_display_name),
        "server_version": _server_version(),
        "api_url": _clean(settings.client_api_url),
        "account_url": _clean(settings.client_account_url),
        "auth": auth,
        "features": {
            "trash": settings.soft_delete_enabled,
            # inline intake = no presigned URLs; clients use multipart /api/upload
            "presigned_upload": settings.ingest_intake_provider != "inline",
            "jobs": True,
        },
    }


@router.get("/client-config")
async def client_config(response: Response):
    """Public client configuration for native apps (no auth, no provider calls)."""
    # Short cache: config changes (e.g. a new app client) should reach clients quickly.
    try:
        config = build_client_config()
    except MisconfiguredClientAuth as e:
        logger.error("client-config: %s", e)
        raise HTTPException(status_code=503, detail="Server sign-in is not configured",
                            headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "public, max-age=300"
    return config
