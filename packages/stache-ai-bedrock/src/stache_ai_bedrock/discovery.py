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
   A check that fails for a transient reason (throttling, 5xx, timeout) marks
   the result incomplete so the caller caches it briefly, not for the full TTL.

LEGACY/EOL models, non-chat models (embeddings, image, speech) and models
known not to work for question answering (``_EXCLUDED_PREFIXES``) are left
out. The result is cached; callers fall back to the curated list on error.

IAM (read-only): bedrock:ListFoundationModels, bedrock:ListInferenceProfiles,
bedrock:GetFoundationModelAvailability.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor
from typing import Iterable

from stache_ai.providers.base import ModelInfo

logger = logging.getLogger(__name__)

#: Models whose output is text but that are not chat models.
_NOT_CHAT = ("embed", "rerank", "guard", "safeguard", "titan-tg1")

#: Chat models the account can call but that don't work for Stache's
#: question answering. Matched against the base model id (profile prefix
#: stripped) by prefix, so every version of a family is covered.
#:
#: amazon.ergo-: Amazon Ergo is a coding model that always reasons before it
#:   answers. Tested 2026-12-02 in us-east-1 on a one-line RAG answer:
#:   - 11-37s per answer vs ~0.5s for Nova Pro / Claude Haiku. Bedrock's
#:     `reasoning_effort` only goes down to "low" ("none" is a 400) and made
#:     no measurable difference.
#:   - It rejects the `temperature` field Stache always sends ("This model
#:     doesn't support the temperature field"), so picking it failed outright.
#:   - AWS recommends maxTokens >= 8192 because reasoning spends the budget
#:     first; Stache's 1024 default would give empty or cut-off answers.
#:   Revisit if AWS adds a no-reasoning mode.
_EXCLUDED_PREFIXES = ("amazon.ergo-",)

# Tiers match whole words of the model id ("gpt-oss-120b" is premium, not
# "fast" because it ends in "20b"; "minimax" is not "mini").
_FAST = {"haiku", "micro", "lite", "mini", "nano", "small", "scout", "flash",
         "1b", "3b", "4b", "7b", "8b", "9b", "11b", "12b", "14b", "20b", "30b", "32b"}
_PREMIUM = {"opus", "premier", "large", "120b", "405b", "675b", "r1"}

#: Provider display order in the picker; unknown providers sort after these.
_PROVIDER_ORDER = ("anthropic", "amazon", "openai", "meta", "mistral", "deepseek", "cohere", "qwen", "ai21", "writer")
_TIER_ORDER = {"fast": 0, "balanced": 1, "premium": 2}


#: Errors that mean "this model is not available to this account". Anything
#: else from an availability check (throttling, 5xx, timeouts) is transient.
_UNAVAILABLE_CODES = {"AccessDeniedException", "ValidationException", "ResourceNotFoundException"}

#: Inference-profile id prefix: "us.", "eu.", "apac.", "jp.", "au.", "ca.",
#: "us-gov.", "global." ...
_PROFILE_PREFIX = re.compile(
    r"^(?:us|us-gov|eu|apac|global|ca|jp|au|kr|in|uk|sa|me|mx|il|af)\.(?=[^.]+\.)")


def geo_prefix(region: str) -> str:
    """Inference-profile geography for a region: us-east-1 -> "us"."""
    head = (region or "").split("-", 1)[0]
    if (region or "").startswith("us-gov-"):
        return "us-gov"
    return {"ap": "apac"}.get(head, head)


def base_model_id(model_id: str) -> str:
    """Strip an inference-profile prefix: "us.anthropic.claude-x" -> "anthropic.claude-x"."""
    return _PROFILE_PREFIX.sub("", model_id or "", count=1)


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
    if len(words) > 1 and words[-1] in ("ai", "labs"):
        words = words[:-1]
    return "".join(words) or "other"


def parse_providers(raw: str | None) -> set[str] | None:
    """"anthropic, Mistral AI" -> {"anthropic", "mistral"}; "*" or blank -> None (all).

    Names may be given as Bedrock reports them or as their short key.
    """
    names = {provider_key(p) for p in (raw or "").split(",") if p.strip()}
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
    items, token, seen = [], None, set()
    while True:
        page = getattr(client, method)(**kwargs, **({"nextToken": token} if token else {}))
        items.extend(page.get(key) or [])
        token = page.get("nextToken")
        if not isinstance(token, str) or not token or token in seen:
            return items
        seen.add(token)


def _profiles_by_model(client, region: str) -> dict[str, str]:
    """Base model id -> the inference profile id to call it with.

    ``ListInferenceProfiles`` only returns profiles callable from this
    region, so any of them works. A geographic profile is preferred over
    "global." so data stays in a geography: this region's own ("us." in
    us-east-1) first, then any other ("jp." or "apac." in ap-northeast-1,
    "us." in ca-central-1), then "global.".
    """
    geo = geo_prefix(region)

    def rank(prefix: str) -> int:
        return 0 if prefix == geo else 2 if prefix == "global" else 1

    best: dict[str, tuple[int, str]] = {}
    for profile in _paginate(client, "list_inference_profiles", "inferenceProfileSummaries",
                             typeEquals="SYSTEM_DEFINED"):
        if profile.get("status") != "ACTIVE":
            continue
        pid = profile.get("inferenceProfileId", "")
        r = rank(pid.split(".", 1)[0])
        for model in profile.get("models") or []:
            base = _model_id_from_arn(model.get("modelArn", ""))
            if base and (base not in best or (r, pid) < best[base]):
                best[base] = (r, pid)
    return {base: pid for base, (_, pid) in best.items()}


@dataclass
class Discovery:
    models: list[ModelInfo]
    #: False when some availability checks failed transiently, so models may
    #: be missing; cache it briefly.
    complete: bool = True


def discover_models(client, region: str, **kwargs) -> list[ModelInfo]:
    """Chat models this account can call now, in picker order (see discover())."""
    return discover(client, region, **kwargs).models


def discover(client, region: str, *, providers: set[str] | None = None,
             availability_workers: int = 8) -> Discovery:
    """Chat models this account can call now, in picker order.

    ``client`` is a boto3 ``bedrock`` (control plane) client; ``providers``
    limits the result to those provider names (None = all). Raises on
    list-API errors; the caller decides whether to fall back.
    """
    profiles = _profiles_by_model(client, region)
    candidates: list[tuple[str, dict]] = []   # (id to call, foundation model summary)
    for fm in _paginate(client, "list_foundation_models", "modelSummaries", byOutputModality="TEXT"):
        model_id = fm.get("modelId", "")
        if (fm.get("modelLifecycle") or {}).get("status") != "ACTIVE":
            continue
        if any(k in model_id.lower() for k in _NOT_CHAT):
            continue
        if base_model_id(model_id).lower().startswith(_EXCLUDED_PREFIXES):
            continue  # callable, but unusable for Stache (see _EXCLUDED_PREFIXES)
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
        """-> (call_id, fm, available, transient_failure)"""
        call_id, fm = item
        try:
            return call_id, fm, _is_available(client.get_foundation_model_availability(modelId=fm["modelId"])), False
        except Exception as e:  # one model's check must not sink the list
            code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code")
            if code in _UNAVAILABLE_CODES:
                logger.debug("availability check refused for %s: %s", fm.get("modelId"), e)
                return call_id, fm, False, False
            logger.warning("availability check failed for %s: %s", fm.get("modelId"), e)
            return call_id, fm, False, True

    with ThreadPoolExecutor(max_workers=availability_workers) as pool:
        checked = list(pool.map(check, seen.items()))

    models = [
        ModelInfo(call_id, fm.get("modelName") or call_id, provider_key(fm.get("providerName")),
                  tier_for(call_id))
        for call_id, fm, ok, _ in checked if ok
    ]
    return Discovery(sort_models(models), complete=not any(t for *_, t in checked))


def sort_models(models: Iterable[ModelInfo]) -> list[ModelInfo]:
    def key(m: ModelInfo):
        provider_rank = _PROVIDER_ORDER.index(m.provider) if m.provider in _PROVIDER_ORDER else len(_PROVIDER_ORDER)
        return (provider_rank, m.provider, _TIER_ORDER.get(m.tier, 1), m.name.lower())
    return sorted(models, key=key)
