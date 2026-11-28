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

from fastapi import APIRouter, Response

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


def _auth_provider() -> str:
    if settings.client_auth_provider:
        return settings.client_auth_provider
    if settings.client_cognito_domain and settings.client_cognito_client_id:
        return "cognito"
    return "none"


def build_client_config() -> dict:
    provider = _auth_provider()
    auth: dict = {"provider": provider}
    if provider == "cognito":
        domain = (settings.client_cognito_domain or "").strip()
        domain = domain.removeprefix("https://").removeprefix("http://").rstrip("/")
        if not domain or not settings.client_cognito_client_id:
            # Misconfigured: say so rather than advertise a login that can't work.
            logger.warning("client-config: cognito selected but CLIENT_COGNITO_DOMAIN/"
                           "CLIENT_COGNITO_CLIENT_ID unset")
        auth["cognito"] = {
            "domain": domain or None,
            "client_id": settings.client_cognito_client_id,
            "region": settings.aws_region,
            "scopes": settings.client_cognito_scopes.split(),
            "redirect_uri": NATIVE_REDIRECT_URI,
            "logout_uri": NATIVE_LOGOUT_URI,
        }

    return {
        "schema": SCHEMA_VERSION,
        "name": settings.client_display_name,
        "server_version": _server_version(),
        "api_url": settings.client_api_url,
        "account_url": settings.client_account_url,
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
    response.headers["Cache-Control"] = "public, max-age=300"
    return build_client_config()
