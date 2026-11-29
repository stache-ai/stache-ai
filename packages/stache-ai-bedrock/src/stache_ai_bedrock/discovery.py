"""Which Bedrock chat models this account can actually call.

A hardcoded list goes stale: AWS retires models (Command R: "end of its
life"), marks them LEGACY (Sonnet 4.5: callable only by accounts that used it
in the last 30 days), and ships new ones that need their Marketplace terms
accepted before the first call (Sonnet 5.5, GPT-5.5). So the model picker is
built from the account itself:

1. ``ListFoundationModels`` (text output only): name, provider, lifecycle and
   whether the model needs an inference profile.
2. ``ListInferenceProfiles``: the ``us.``/``eu.``/``apac.``/``global.`` ids
   that newer models must be called through.
3. ``GetFoundationModelAvailability`` per candidate: drops models whose terms
   are not accepted, or that are not authorized or entitled for this account.

LEGACY/EOL models and non-chat models (embeddings, image, speech) are left
out. The result is cached; callers fall back to the curated list on error.

IAM (read-only): bedrock:ListFoundationModels, bedrock:ListInferenceProfiles,
bedrock:GetFoundationModelAvailability.
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Iterable

from stache_ai.providers.base import ModelInfo

logger = logging.getLogger(__name__)

#: Models whose output is text but that are not chat models.
_NOT_CHAT = ("embed", "rerank", "guard", "safeguard", "titan-tg1")

# Tiers match whole words of the model id ("gpt-oss-120b" is premium, not
# "fast" because it ends in "20b"; "minimax" is not "mini").
_FAST = {"haiku", "micro", "lite", "mini", "nano", "scout", "flash",
         "1b", "3b", "4b", "8b", "9b", "11b", "12b", "14b", "20b", "30b", "32b"}
_PREMIUM = {"opus", "premier", "large", "120b", "405b", "675b", "r1"}

#: Provider display order in the picker; unknown providers sort after these.
_PROVIDER_ORDER = ("anthropic", "amazon", "openai", "meta", "mistral", "deepseek", "cohere", "qwen", "ai21", "writer")
_TIER_ORDER = {"fast": 0, "balanced": 1, "premium": 2}


def geo_prefix(region: str) -> str:
    """Inference-profile geography for a region: us-east-1 -> "us"."""
    head = (region or "").split("-", 1)[0]
    return {"ap": "apac"}.get(head, head)


def tier_for(model_id: str) -> str:
    words = set(re.split(r"[^a-z0-9]+", model_id.lower()))
    if words & _PREMIUM:
        return "premium"
    if words & _FAST:
        return "fast"
    return "balanced"


def provider_key(provider_name: str | None) -> str:
    """Bedrock's providerName as a short key: "Mistral AI" -> "mistral",
    "Moonshot AI" -> "moonshot", "xAI" -> "xai"."""
    words = (provider_name or "").lower().split()
    if len(words) > 1 and words[-1] == "ai":
        words = words[:-1]
    return "".join(words) or "other"


def parse_providers(raw: str | None) -> set[str] | None:
    """"anthropic, Amazon" -> {"anthropic", "amazon"}; "*" or blank -> None (all)."""
    names = {p.strip().lower() for p in (raw or "").split(",") if p.strip()}
    return None if not names or "*" in names else names


def _model_id_from_arn(arn: str) -> str:
    return arn.rsplit("/", 1)[-1]


def _is_available(availability: dict) -> bool:
    return (
        (availability.get("agreementAvailability") or {}).get("status") == "AVAILABLE"
        and availability.get("authorizationStatus") == "AUTHORIZED"
        and availability.get("entitlementAvailability") == "AVAILABLE"
        and availability.get("regionAvailability") == "AVAILABLE"
    )


def _paginate(client, method: str, key: str, **kwargs) -> list:
    items, token = [], None
    while True:
        page = getattr(client, method)(**kwargs, **({"nextToken": token} if token else {}))
        items.extend(page.get(key) or [])
        token = page.get("nextToken")
        if not isinstance(token, str) or not token:
            return items


def _profiles_by_model(client, region: str) -> dict[str, str]:
    """Base model id -> the inference profile id to call it with.

    Prefers this region's geography ("us.") over "global." so data stays in
    the geography the operator deployed to.
    """
    geo = geo_prefix(region)
    best: dict[str, str] = {}
    for profile in _paginate(client, "list_inference_profiles", "inferenceProfileSummaries",
                             typeEquals="SYSTEM_DEFINED"):
        if profile.get("status") != "ACTIVE":
            continue
        pid = profile.get("inferenceProfileId", "")
        prefix = pid.split(".", 1)[0]
        if prefix not in (geo, "global"):
            continue
        for model in profile.get("models") or []:
            base = _model_id_from_arn(model.get("modelArn", ""))
            if base and (base not in best or prefix == geo):
                best[base] = pid
    return best


def discover_models(client, region: str, *, providers: set[str] | None = None,
                    availability_workers: int = 8) -> list[ModelInfo]:
    """Chat models this account can call now, in picker order.

    ``client`` is a boto3 ``bedrock`` (control plane) client; ``providers``
    limits the result to those provider names (None = all). Raises on API
    errors; the caller decides whether to fall back.
    """
    profiles = _profiles_by_model(client, region)
    candidates: list[tuple[str, dict]] = []   # (id to call, foundation model summary)
    for fm in _paginate(client, "list_foundation_models", "modelSummaries", byOutputModality="TEXT"):
        model_id = fm.get("modelId", "")
        if (fm.get("modelLifecycle") or {}).get("status") != "ACTIVE":
            continue
        if any(k in model_id.lower() for k in _NOT_CHAT):
            continue
        if "SPEECH" in (fm.get("inputModalities") or []) or "SPEECH" in (fm.get("outputModalities") or []):
            continue  # speech-to-speech / audio models, not chat
        if providers is not None and provider_key(fm.get("providerName")) not in providers:
            continue
        inference = fm.get("inferenceTypesSupported") or []
        if model_id in profiles:
            candidates.append((profiles[model_id], fm))
        elif "ON_DEMAND" in inference:
            candidates.append((model_id, fm))
        # Otherwise only provisioned throughput: not callable on demand.

    # Some models are listed once per context-window variant ("...:0:200k");
    # keep one entry per id we would actually call.
    seen: dict[str, dict] = {}
    for call_id, fm in candidates:
        seen.setdefault(call_id, fm)

    def check(item):
        call_id, fm = item
        try:
            return call_id, fm, _is_available(client.get_foundation_model_availability(modelId=fm["modelId"]))
        except Exception as e:  # one model's check must not sink the list
            logger.debug("availability check failed for %s: %s", fm.get("modelId"), e)
            return call_id, fm, False

    with ThreadPoolExecutor(max_workers=availability_workers) as pool:
        checked = list(pool.map(check, seen.items()))

    models = [
        ModelInfo(call_id, fm.get("modelName") or call_id, provider_key(fm.get("providerName")),
                  tier_for(call_id))
        for call_id, fm, ok in checked if ok
    ]
    return sort_models(models)


def sort_models(models: Iterable[ModelInfo]) -> list[ModelInfo]:
    def key(m: ModelInfo):
        provider_rank = _PROVIDER_ORDER.index(m.provider) if m.provider in _PROVIDER_ORDER else len(_PROVIDER_ORDER)
        return (provider_rank, m.provider, _TIER_ORDER.get(m.tier, 1), m.name.lower())
    return sorted(models, key=key)
