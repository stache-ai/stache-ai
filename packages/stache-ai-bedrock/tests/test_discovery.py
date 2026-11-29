"""Model picker discovery: what the account can call, not a hardcoded list."""
from unittest.mock import patch

import pytest

from stache_ai_bedrock.discovery import discover_models, geo_prefix, parse_providers, provider_key, tier_for


def fm(model_id, name, provider="Anthropic", status="ACTIVE", inference=("INFERENCE_PROFILE",),
       inputs=("TEXT",), outputs=("TEXT",)):
    return {"modelId": model_id, "modelName": name, "providerName": provider,
            "modelLifecycle": {"status": status}, "inferenceTypesSupported": list(inference),
            "inputModalities": list(inputs), "outputModalities": list(outputs)}


def profile(pid, *base_ids):
    return {"inferenceProfileId": pid, "status": "ACTIVE",
            "models": [{"modelArn": f"arn:aws:bedrock:us-east-1::foundation-model/{b}"} for b in base_ids]}


AVAILABLE = {"agreementAvailability": {"status": "AVAILABLE"}, "authorizationStatus": "AUTHORIZED",
             "entitlementAvailability": "AVAILABLE", "regionAvailability": "AVAILABLE"}
NO_AGREEMENT = {**AVAILABLE, "agreementAvailability": {"status": "NOT_AVAILABLE"}}


class FakeBedrock:
    def __init__(self, models, profiles, availability, page_size=2):
        self.models, self.profiles, self.availability, self.page_size = models, profiles, availability, page_size

    def _page(self, items, key, nextToken=None):
        start = int(nextToken or 0)
        page = {key: items[start:start + self.page_size]}
        if start + self.page_size < len(items):
            page["nextToken"] = str(start + self.page_size)
        return page

    def list_foundation_models(self, byOutputModality=None, nextToken=None):
        return self._page(self.models, "modelSummaries", nextToken)

    def list_inference_profiles(self, typeEquals=None, nextToken=None):
        return self._page(self.profiles, "inferenceProfileSummaries", nextToken)

    def get_foundation_model_availability(self, modelId):
        if modelId not in self.availability:
            raise RuntimeError("boom")
        return self.availability[modelId]


def test_lists_only_callable_chat_models_via_profiles():
    client = FakeBedrock(
        models=[
            fm("anthropic.claude-sonnet-4-6", "Claude Sonnet 4.6"),
            fm("anthropic.claude-sonnet-5-5", "Claude Sonnet 5.5"),              # terms not accepted
            fm("anthropic.claude-sonnet-4-5-20250929-v1:0", "Claude Sonnet 4.5", status="LEGACY"),
            fm("cohere.command-r-v1:0", "Command R", provider="Cohere", status="LEGACY", inference=("ON_DEMAND",)),
            fm("openai.gpt-oss-120b-1:0", "gpt-oss-120b", provider="OpenAI", inference=("ON_DEMAND",)),
            fm("amazon.nova-2-sonic-v1:0", "Nova 2 Sonic", provider="Amazon", inference=("ON_DEMAND",),
               inputs=("SPEECH",), outputs=("SPEECH", "TEXT")),
            fm("cohere.embed-v4:0", "Embed v4", provider="Cohere"),
            fm("anthropic.claude-haiku-4-5-20251001-v1:0", "Claude Haiku 4.5"),  # availability check errors
            fm("meta.llama-provisioned", "Provisioned only", provider="Meta", inference=("PROVISIONED",)),
        ],
        profiles=[
            profile("global.anthropic.claude-sonnet-4-6", "anthropic.claude-sonnet-4-6"),
            profile("us.anthropic.claude-sonnet-4-6", "anthropic.claude-sonnet-4-6"),
            profile("eu.anthropic.claude-sonnet-5-5", "anthropic.claude-sonnet-5-5"),
            profile("us.anthropic.claude-sonnet-5-5", "anthropic.claude-sonnet-5-5"),
            profile("us.cohere.embed-v4:0", "cohere.embed-v4:0"),
            profile("us.anthropic.claude-haiku-4-5-20251001-v1:0", "anthropic.claude-haiku-4-5-20251001-v1:0"),
        ],
        availability={
            "anthropic.claude-sonnet-4-6": AVAILABLE,
            "anthropic.claude-sonnet-5-5": NO_AGREEMENT,
            "openai.gpt-oss-120b-1:0": AVAILABLE,
            "amazon.nova-2-sonic-v1:0": AVAILABLE,
            "cohere.embed-v4:0": AVAILABLE,
        },
    )
    models = discover_models(client, "us-east-1")
    assert [(m.id, m.provider, m.tier) for m in models] == [
        ("us.anthropic.claude-sonnet-4-6", "anthropic", "balanced"),   # us. preferred over global.
        ("openai.gpt-oss-120b-1:0", "openai", "premium"),
    ]


def test_provider_allowlist():
    client = FakeBedrock(
        models=[fm("mistral.mistral-large-3", "Mistral Large 3", provider="Mistral AI", inference=("ON_DEMAND",)),
                fm("xai.grok-4.7", "Grok 4.7", provider="xAI", inference=("ON_DEMAND",))],
        profiles=[], availability={"mistral.mistral-large-3": AVAILABLE, "xai.grok-4.7": AVAILABLE})
    assert [m.id for m in discover_models(client, "us-east-1", providers=parse_providers("mistral"))] == ["mistral.mistral-large-3"]
    assert len(discover_models(client, "us-east-1", providers=parse_providers("*"))) == 2


@pytest.mark.parametrize("model_id,tier", [
    ("openai.gpt-oss-120b-1:0", "premium"), ("openai.gpt-oss-20b-1:0", "fast"),
    ("minimax.minimax-m2", "balanced"), ("us.anthropic.claude-haiku-4-5-20251001-v1:0", "fast"),
    ("us.anthropic.claude-opus-4-5-20251101-v1:0", "premium"), ("us.amazon.nova-pro-v1:0", "balanced"),
])
def test_tier_matches_whole_words(model_id, tier):
    assert tier_for(model_id) == tier


def test_names_and_prefixes():
    assert provider_key("Mistral AI") == "mistral" and provider_key("xAI") == "xai"
    assert geo_prefix("us-east-1") == "us" and geo_prefix("ap-southeast-2") == "apac" and geo_prefix("eu-west-1") == "eu"
    assert parse_providers(" Anthropic, amazon ") == {"anthropic", "amazon"} and parse_providers("") is None


class _Settings:
    aws_region = "us-east-1"
    bedrock_llm_model = "us.amazon.nova-pro-v1:0"
    bedrock_model_providers = "*"


def _provider(control):
    from stache_ai_bedrock.llm import BedrockLLMProvider
    with patch("stache_ai_bedrock.llm.boto3.client", side_effect=lambda svc, **kw: control if svc == "bedrock" else object()):
        provider = BedrockLLMProvider(_Settings())
        return provider, provider.get_available_models()


def test_provider_falls_back_and_keeps_default_listed():
    from stache_ai_bedrock.llm import BEDROCK_ALL_MODELS

    class Broken:
        def list_inference_profiles(self, **kw):
            raise RuntimeError("AccessDenied: bedrock:ListInferenceProfiles")

    _, models = _provider(Broken())
    assert {m.id for m in models} == {m.id for m in BEDROCK_ALL_MODELS}


def test_configured_default_is_always_offered():
    client = FakeBedrock(models=[fm("anthropic.claude-sonnet-4-6", "Claude Sonnet 4.6")],
                         profiles=[profile("us.anthropic.claude-sonnet-4-6", "anthropic.claude-sonnet-4-6")],
                         availability={"anthropic.claude-sonnet-4-6": AVAILABLE})
    _, models = _provider(client)
    assert {m.id for m in models} == {"us.anthropic.claude-sonnet-4-6", "us.amazon.nova-pro-v1:0"}


def test_refused_model_is_hidden_until_refresh():
    from botocore.exceptions import ClientError

    client = FakeBedrock(models=[fm("xai.grok-4.7", "Grok 4.7", provider="xAI", inference=("ON_DEMAND",))],
                         profiles=[], availability={"xai.grok-4.7": AVAILABLE})
    provider, models = _provider(client)
    assert "xai.grok-4.7" in {m.id for m in models}

    class Runtime:
        def converse(self, **kw):
            raise ClientError({"Error": {"Code": "AccessDeniedException",
                                         "Message": "xai.grok-4.7 is not available for this account."}}, "Converse")

    provider.client = Runtime()
    with pytest.raises(RuntimeError, match="not available for this account"):
        provider.generate_with_model("hi", "xai.grok-4.7")
    assert "xai.grok-4.7" not in {m.id for m in provider.get_available_models()}
