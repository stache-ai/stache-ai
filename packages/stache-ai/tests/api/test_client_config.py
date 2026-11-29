"""GET /api/client-config: public discovery for native clients."""
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from stache_ai.api.main import app
from stache_ai.config import settings


@pytest.fixture
def client():
    return TestClient(app)


def _set(monkeypatch, **kw):
    for k, v in kw.items():
        monkeypatch.setattr(settings, k, v)


def test_defaults_to_no_auth(client, monkeypatch):
    _set(monkeypatch, client_auth_provider=None, client_cognito_domain=None,
         client_cognito_client_id=None, ingest_intake_provider="inline")
    r = client.get("/api/client-config")
    assert r.status_code == 200
    body = r.json()
    assert body["schema"] == 1
    assert body["auth"] == {"provider": "none"}
    assert body["features"]["presigned_upload"] is False
    assert "max-age" in r.headers["cache-control"]


def test_cognito_inferred_and_normalized(client, monkeypatch):
    _set(monkeypatch, client_auth_provider=None,
         client_cognito_domain="https://x.auth.us-east-1.amazoncognito.com/",
         client_cognito_client_id="abc123", client_cognito_scopes="openid email",
         aws_region="us-east-1", ingest_intake_provider="s3")
    body = client.get("/api/client-config").json()
    cog = body["auth"]["cognito"]
    assert body["auth"]["provider"] == "cognito"
    assert cog["domain"] == "x.auth.us-east-1.amazoncognito.com"
    assert cog["client_id"] == "abc123"
    assert cog["scopes"] == ["openid", "email"]
    assert cog["redirect_uri"] == "stache://auth"
    assert body["features"]["presigned_upload"] is True


def test_explicit_apikey(client, monkeypatch):
    _set(monkeypatch, client_auth_provider="apikey")
    assert client.get("/api/client-config").json()["auth"] == {"provider": "apikey"}


def test_never_touches_the_pipeline(client, monkeypatch):
    """Cold serverless callers must not pay provider init for discovery."""
    _set(monkeypatch, client_auth_provider=None)
    with patch("stache_ai.rag.pipeline.get_pipeline", side_effect=AssertionError("pipeline used")):
        assert client.get("/api/client-config").status_code == 200


def test_no_secrets_leak(client, monkeypatch):
    _set(monkeypatch, anthropic_api_key="sk-secret", qdrant_api_key="q-secret",
         client_auth_provider="cognito", client_cognito_domain="d", client_cognito_client_id="c")
    text = client.get("/api/client-config").text
    assert "secret" not in text


def test_account_url_advertised_when_set(client, monkeypatch):
    _set(monkeypatch, client_account_url=None)
    assert client.get("/api/client-config").json()["account_url"] is None
    _set(monkeypatch, client_account_url="https://account.example.com")
    body = client.get("/api/client-config").json()
    assert body["account_url"] == "https://account.example.com"


def test_misconfigured_cognito_is_not_advertised(client, monkeypatch):
    _set(monkeypatch, client_auth_provider="cognito", client_cognito_domain="  ",
         client_cognito_client_id="abc")
    r = client.get("/api/client-config")
    assert r.status_code == 503
    assert r.headers["cache-control"] == "no-store"


def test_blank_values_are_null_not_empty(client, monkeypatch):
    _set(monkeypatch, client_auth_provider="", client_cognito_domain="",
         client_cognito_client_id="", client_api_url="", client_account_url=" ",
         client_display_name="")
    body = client.get("/api/client-config").json()
    assert body["auth"] == {"provider": "none"}
    assert body["api_url"] is None and body["account_url"] is None and body["name"] is None


@pytest.mark.parametrize("raw,expected", [("", None), ("  ", None), ("Cognito", "cognito"),
                                          (" APIKEY ", "apikey"), ("none", "none")])
def test_auth_provider_env_is_normalized(monkeypatch, raw, expected):
    """A blank or mis-cased CLIENT_AUTH_PROVIDER must not stop the API from starting."""
    from stache_ai.config import Settings
    monkeypatch.setenv("CLIENT_AUTH_PROVIDER", raw)
    monkeypatch.setenv("CLIENT_API_URL", "")
    s = Settings()
    assert s.client_auth_provider == expected
    assert s.client_api_url is None
