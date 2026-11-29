"""AWS Bedrock LLM provider - Native AWS LLM access via IAM

Uses the Converse API which supports inference profiles for newer Claude models.
Inference profiles (e.g., us.anthropic.claude-sonnet-4-5-20250929-v1:0) are required
for on-demand access to Claude 3.5+ and 4.x models.
"""

import logging
import threading
import time
from typing import List, Dict, Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from stache_ai.providers.base import LLMProvider, ModelInfo
from stache_ai.providers.tool_types import (
    ToolSpec, ToolCall, ToolUseResult, Message, ToolResponse
)
from stache_ai.config import Settings

from .discovery import base_model_id, discover, geo_prefix, parse_providers, sort_models

logger = logging.getLogger(__name__)

# Fallback picker list, used only when the account can't be asked (see
# discovery.py): models that were ACTIVE in us-east-1 as of 2026-11. The live
# list comes from the account and also includes newer models once their terms
# are accepted.
BEDROCK_CLAUDE_MODELS = [
    ModelInfo("us.anthropic.claude-haiku-4-5-20251001-v1:0", "Claude Haiku 4.5", "anthropic", "fast"),
    ModelInfo("us.anthropic.claude-sonnet-4-6", "Claude Sonnet 4.6", "anthropic", "balanced"),
    ModelInfo("us.anthropic.claude-opus-4-5-20251101-v1:0", "Claude Opus 4.5", "anthropic", "premium"),
]

BEDROCK_OTHER_MODELS = [
    ModelInfo("us.amazon.nova-micro-v1:0", "Amazon Nova Micro", "amazon", "fast"),
    ModelInfo("us.amazon.nova-lite-v1:0", "Amazon Nova Lite", "amazon", "fast"),
    ModelInfo("us.amazon.nova-pro-v1:0", "Amazon Nova Pro", "amazon", "balanced"),
    ModelInfo("openai.gpt-oss-120b-1:0", "gpt-oss-120b", "openai", "premium"),
    ModelInfo("us.meta.llama3-3-70b-instruct-v1:0", "Llama 3.3 70B Instruct", "meta", "balanced"),
]

BEDROCK_ALL_MODELS = BEDROCK_CLAUDE_MODELS + BEDROCK_OTHER_MODELS

#: How long a discovered model list is reused before asking the account again.
MODEL_DISCOVERY_TTL_SECONDS = 3600
#: After a failed or incomplete discovery, wait this long before trying again.
MODEL_DISCOVERY_RETRY_SECONDS = 300
#: The picker must answer fast even when the control plane is unreachable
#: (e.g. a private subnet with only a bedrock-runtime endpoint): fail over to
#: the fallback list in seconds, not minutes.
_CONTROL_PLANE_CONFIG = Config(connect_timeout=3, read_timeout=5,
                               retries={"max_attempts": 2, "mode": "standard"})


def fallback_models(region: str) -> List[ModelInfo]:
    """The fallback list for this region.

    The curated ids are US profiles. Elsewhere only the Claude models are
    offered, through their global. profiles (which exist for all three);
    Nova and Llama have no profile known to exist in every geography.
    """
    if geo_prefix(region) == "us":
        return list(BEDROCK_ALL_MODELS)
    return [ModelInfo("global." + m.id[3:], m.name, m.provider, m.tier) for m in BEDROCK_CLAUDE_MODELS]


class BedrockLLMProvider(LLMProvider):
    """AWS Bedrock LLM provider for Lambda-native deployments

    Uses the Converse API which:
    - Supports inference profiles (required for Claude 3.5+, 4.x models)
    - Provides a unified interface across model families
    - Handles model-specific formatting automatically

    Required IAM permissions:
    - bedrock:InvokeModel
    - for the model picker (optional; without them it shows a fallback list):
      bedrock:ListFoundationModels, bedrock:ListInferenceProfiles,
      bedrock:GetFoundationModelAvailability

    Note: Newer Claude models require inference profile IDs (e.g., us.anthropic.claude-*)
    not direct model IDs (e.g., anthropic.claude-*). Use list-inference-profiles to find
    the correct ID for your model.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = boto3.client(
            'bedrock-runtime',
            region_name=settings.aws_region
        )
        self.model_id = settings.bedrock_llm_model
        self._models_cache: List[ModelInfo] | None = None
        self._models_cached_at = 0.0
        self._models_ttl = 0.0
        self._models_lock = threading.Lock()
        self._models_refreshing = False
        # Listed models that were refused when called (AWS's availability
        # check is not complete): hidden until the next refresh.
        self._refused_models: set[str] = set()
        logger.info(f"Bedrock LLM provider initialized: {self.model_id}")

    def generate(self, prompt: str, *, context=None, **kwargs) -> str:
        """Generate text from prompt using Bedrock Converse API.

        ``context`` is the optional request context (caller identity /
        correlation); keyword-only, accepted and ignored here.
        """
        max_tokens = kwargs.get('max_tokens', 1024)
        temperature = kwargs.get('temperature', 0)

        return self._converse(prompt, max_tokens, temperature)

    def _converse(self, prompt: str, max_tokens: int, temperature: float) -> str:
        """Generate using Bedrock Converse API (supports all model families)"""
        try:
            response = self.client.converse(
                modelId=self.model_id,
                messages=[
                    {
                        "role": "user",
                        "content": [{"text": prompt}]
                    }
                ],
                inferenceConfig={
                    "maxTokens": max_tokens,
                    "temperature": temperature
                }
            )

            # Extract text from response
            output_message = response.get('output', {}).get('message', {})
            content_blocks = output_message.get('content', [])

            # Concatenate all text blocks
            text_parts = []
            for block in content_blocks:
                if 'text' in block:
                    text_parts.append(block['text'])

            return ''.join(text_parts)

        except ClientError as e:
            error_code = e.response['Error']['Code']
            error_msg = e.response['Error'].get('Message', str(e))

            if error_code == 'AccessDeniedException':
                raise RuntimeError(
                    f"Access denied to Bedrock model '{self.model_id}'. "
                    "Ensure the model is enabled in your AWS account and IAM permissions are configured."
                ) from e
            elif error_code == 'ThrottlingException':
                raise RuntimeError(
                    f"Bedrock request throttled for model '{self.model_id}'. "
                    "Consider implementing retry logic or reducing request rate."
                ) from e
            elif error_code == 'ModelNotReadyException':
                raise RuntimeError(
                    f"Bedrock model '{self.model_id}' is not ready. Please try again later."
                ) from e
            elif error_code == 'ValidationException':
                # Check if it's the inference profile error
                if 'inference profile' in error_msg.lower():
                    raise ValueError(
                        f"Model '{self.model_id}' requires an inference profile. "
                        "Use 'aws bedrock list-inference-profiles' to find the correct ID. "
                        f"Example: us.anthropic.claude-sonnet-4-5-20250929-v1:0"
                    ) from e
                raise ValueError(
                    f"Invalid request to Bedrock model '{self.model_id}': {error_msg}"
                ) from e
            else:
                logger.error(f"Bedrock error ({error_code}): {e}")
                raise

    def generate_with_context(
        self,
        query: str,
        context: List[Dict[str, Any]],
        *,
        request_context=None,
        **kwargs
    ) -> str:
        """Generate answer with context (RAG).

        ``context`` is the RAG chunk list; ``request_context`` is the optional
        request context (caller identity), forwarded to the nested generate().
        """
        prompt = self._build_rag_prompt(query, context)
        return self.generate(prompt, context=request_context, **kwargs)

    def _build_rag_prompt(self, query: str, context: List[Dict[str, Any]]) -> str:
        """Build the RAG prompt from query and context"""
        context_str = "\n\n".join([
            f"[Source {i+1}]\n{chunk['content']}"
            for i, chunk in enumerate(context)
        ])

        return f"""You are a helpful AI assistant with access to the user's knowledge base.

Answer the question directly using the information below. Do not mention "context", "provided information", or reference where the information came from - just answer naturally as if you know this information. If you don't have enough information to answer, simply say you don't have that information.

Information:
{context_str}

Question: {query}

Answer:"""

    def get_available_models(self) -> List[ModelInfo]:
        """Chat models this account can call now (cached), else the fallback list.

        The configured default model is always included so the picker can
        show the current selection.
        """
        # Discovery runs outside the lock: one caller refreshes while the others
        # get the previous list (or the fallback on a cold start) immediately.
        with self._models_lock:
            stale = (self._models_cache is None
                     or time.monotonic() - self._models_cached_at >= self._models_ttl)
            refresh = stale and not self._models_refreshing
            if refresh:
                self._models_refreshing = True
        if refresh:
            result = None
            try:
                result = self._discover()
            finally:
                # Store and release in one step so no caller starts a second
                # refresh in between.
                with self._models_lock:
                    if result is not None:
                        self._models_cache, self._models_ttl = result
                        self._models_cached_at = time.monotonic()
                        self._refused_models.clear()
                    self._models_refreshing = False
        with self._models_lock:
            cache = self._models_cache if self._models_cache is not None else fallback_models(self.settings.aws_region)
            models = [m for m in cache if m.id not in self._refused_models]
        default = base_model_id(self.model_id or "")
        if self.model_id and not any(base_model_id(m.id) == default for m in models):
            models = sort_models(models + [ModelInfo(self.model_id, self.model_id, "configured", "balanced")])
        return models

    def _discover(self) -> tuple[List[ModelInfo], float]:
        """(models, ttl): the account's models, or the fallback list on failure."""
        region = self.settings.aws_region
        try:
            control = boto3.client('bedrock', region_name=region, config=_CONTROL_PLANE_CONFIG)
            found = discover(control, region,
                             providers=parse_providers(getattr(self.settings, "bedrock_model_providers", None)))
            if not found.models:
                raise RuntimeError("no callable chat models found (check the bedrock:List*/"
                                   "GetFoundationModelAvailability permissions and the provider list)")
            if not found.complete:
                logger.warning("Bedrock model discovery incomplete; retrying in %ss", MODEL_DISCOVERY_RETRY_SECONDS)
                return found.models, MODEL_DISCOVERY_RETRY_SECONDS
            return found.models, MODEL_DISCOVERY_TTL_SECONDS
        except Exception as e:
            logger.warning(f"Bedrock model discovery failed, using fallback list: {e}")
            return fallback_models(region), MODEL_DISCOVERY_RETRY_SECONDS

    def get_default_model(self) -> str:
        """Get the configured default model"""
        return self.model_id

    def generate_with_model(
        self,
        prompt: str,
        model_id: str,
        *,
        context=None,
        **kwargs
    ) -> str:
        """Generate text using a specific Bedrock model.

        ``context`` (keyword-only request context) is accepted and ignored.
        """
        max_tokens = kwargs.get('max_tokens', 1024)
        temperature = kwargs.get('temperature', 0)

        return self._converse_with_model(prompt, model_id, max_tokens, temperature)

    def generate_with_context_and_model(
        self,
        query: str,
        context: List[Dict[str, Any]],
        model_id: str,
        *,
        request_context=None,
        **kwargs
    ) -> str:
        """Generate answer with context using a specific model.

        ``context`` is the RAG chunk list; ``request_context`` is forwarded to
        the nested generate_with_model().
        """
        prompt = self._build_rag_prompt(query, context)
        return self.generate_with_model(prompt, model_id, context=request_context, **kwargs)

    def _converse_with_model(
        self,
        prompt: str,
        model_id: str,
        max_tokens: int,
        temperature: float
    ) -> str:
        """Generate using Bedrock Converse API with specified model"""
        try:
            response = self.client.converse(
                modelId=model_id,
                messages=[
                    {
                        "role": "user",
                        "content": [{"text": prompt}]
                    }
                ],
                inferenceConfig={
                    "maxTokens": max_tokens,
                    "temperature": temperature
                }
            )

            # Extract text from response
            output_message = response.get('output', {}).get('message', {})
            content_blocks = output_message.get('content', [])

            text_parts = []
            for block in content_blocks:
                if 'text' in block:
                    text_parts.append(block['text'])

            return ''.join(text_parts)

        except ClientError as e:
            error_code = e.response['Error']['Code']
            error_msg = e.response['Error'].get('Message', str(e))

            if error_code in ('AccessDeniedException', 'ResourceNotFoundException'):
                # Not enabled for this account, LEGACY, or end of life. Hide it
                # from the picker; AWS's message says which.
                if model_id != self.model_id:
                    with self._models_lock:
                        # Only ids the picker offers, so the set stays bounded.
                        if self._models_cache and any(m.id == model_id for m in self._models_cache):
                            self._refused_models.add(model_id)
                raise RuntimeError(
                    f"Bedrock model '{model_id}' is not available: {error_msg}"
                ) from e
            elif error_code == 'ValidationException':
                if 'inference profile' in error_msg.lower():
                    raise ValueError(
                        f"Model '{model_id}' requires an inference profile. "
                        "Use 'aws bedrock list-inference-profiles' to find the correct ID."
                    ) from e
                raise ValueError(
                    f"Invalid request to Bedrock model '{model_id}': {error_msg}"
                ) from e
            else:
                logger.error(f"Bedrock error ({error_code}): {e}")
                raise

    @property
    def capabilities(self) -> set[str]:
        """Bedrock supports structured output via tool use."""
        return {"structured_output", "tool_use"}

    def _validate_schema(self, result: dict, schema: dict) -> dict:
        """Validate LLM output against schema's required fields.

        Args:
            result: The parsed LLM output
            schema: JSON schema with optional 'required' field

        Returns:
            The validated result

        Raises:
            ValueError: If required fields are missing
        """
        required = schema.get("required", [])
        if required:
            missing = [f for f in required if f not in result]
            if missing:
                raise ValueError(f"LLM output missing required fields: {missing}")
        return result

    def generate_structured(
        self,
        prompt: str,
        schema: dict,
        max_tokens: int = 2048,
        temperature: float = 0.0,
        *,
        context=None,
        **kwargs
    ) -> dict:
        """Generate structured output using Bedrock tool use API.

        Supports Nova (Converse API) and Claude (InvokeModel) families.
        """
        import json

        model_id = kwargs.get("model_id", self.model_id)

        try:
            # Nova/Amazon models use Converse API
            if "nova" in model_id.lower() or "amazon" in model_id.lower():
                response = self.client.converse(
                    modelId=model_id,
                    messages=[{"role": "user", "content": [{"text": prompt}]}],
                    toolConfig={
                        "tools": [{
                            "toolSpec": {
                                "name": "extract_data",
                                "description": "Extract structured data from document",
                                "inputSchema": {"json": schema}
                            }
                        }],
                        "toolChoice": {"tool": {"name": "extract_data"}}
                    },
                    inferenceConfig={"maxTokens": max_tokens, "temperature": temperature}
                )

                # Extract tool use response
                for content in response.get("output", {}).get("message", {}).get("content", []):
                    if "toolUse" in content:
                        result = content["toolUse"].get("input", {})
                        return self._validate_schema(result, schema)

                raise ValueError("No tool use found in Converse response")

            # Claude/Anthropic models use InvokeModel with Anthropic format
            elif "anthropic" in model_id.lower() or "claude" in model_id.lower():
                request_body = {
                    "anthropic_version": "bedrock-2023-05-31",
                    "messages": [{"role": "user", "content": prompt}],
                    "tools": [{
                        "name": "extract_data",
                        "description": "Extract structured data from document",
                        "input_schema": schema
                    }],
                    "tool_choice": {"type": "tool", "name": "extract_data"},
                    "max_tokens": max_tokens,
                    "temperature": temperature
                }

                response = self.client.invoke_model(
                    modelId=model_id,
                    contentType="application/json",
                    accept="application/json",
                    body=json.dumps(request_body)
                )

                # Parse response
                result = json.loads(response["body"].read())

                # Extract tool use content
                for content in result.get("content", []):
                    if content.get("type") == "tool_use":
                        tool_result = content.get("input", {})
                        return self._validate_schema(tool_result, schema)

                raise ValueError("No tool use found in InvokeModel response")

            else:
                raise NotImplementedError(
                    f"Unsupported model family: {model_id}. "
                    "Structured output requires Nova or Claude models."
                )

        except ClientError as e:
            error_code = e.response['Error']['Code']
            error_msg = e.response['Error'].get('Message', str(e))

            if error_code == 'AccessDeniedException':
                raise RuntimeError(
                    f"Access denied to Bedrock model '{model_id}'. "
                    "Ensure model is enabled and IAM permissions configured."
                ) from e
            elif error_code == 'ValidationException':
                raise ValueError(
                    f"Invalid request to Bedrock: {error_msg}"
                ) from e
            else:
                logger.error(f"Bedrock error ({error_code}): {e}")
                raise RuntimeError(f"Bedrock API error: {error_msg}") from e

    def generate_with_tools(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        *,
        context=None,
        **kwargs
    ) -> ToolUseResult:
        """Generate with native Bedrock Converse API tool use."""
        if not messages:
            raise ValueError("messages list cannot be empty")

        if not tools:
            raise ValueError("tools list cannot be empty for tool use")

        model_id = kwargs.get("model_id", self.model_id)

        # Convert messages to Bedrock format
        bedrock_messages = self._convert_messages(messages)

        # Convert tools to Bedrock format
        tool_config = {
            "tools": [self._convert_tool_to_bedrock(tool) for tool in tools]
        }

        # Build request
        request = {
            "modelId": model_id,
            "messages": bedrock_messages,
            "toolConfig": tool_config,
            "inferenceConfig": {
                "maxTokens": max_tokens,
                "temperature": temperature
            }
        }

        if system_prompt:
            request["system"] = [{"text": system_prompt}]

        try:
            response = self.client.converse(**request)
            return self._parse_tool_response(response)

        except ClientError as e:
            error_code = e.response['Error']['Code']
            error_msg = e.response['Error'].get('Message', str(e))

            if error_code == 'AccessDeniedException':
                raise RuntimeError(
                    f"Access denied to Bedrock model '{model_id}'. "
                    "Ensure model is enabled and IAM permissions configured."
                ) from e
            elif error_code == 'ThrottlingException':
                raise RuntimeError(
                    f"Bedrock request throttled. Implement backoff."
                ) from e
            elif error_code == 'ValidationException':
                raise ValueError(
                    f"Invalid request to Bedrock: {error_msg}"
                ) from e
            else:
                logger.error(f"Bedrock error ({error_code}): {e}")
                raise RuntimeError(f"Bedrock API error: {error_msg}") from e

    def _convert_tool_to_bedrock(self, tool: ToolSpec) -> dict:
        """Convert ToolSpec to Bedrock Converse API format."""
        return {
            "toolSpec": {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": {"json": tool.input_schema}
            }
        }

    def _convert_messages(self, messages: list[Message]) -> list[dict]:
        """Convert Message objects to Bedrock Converse format."""
        bedrock_messages = []

        for msg in messages:
            content = []

            # Add text content
            if msg.content:
                content.append({"text": msg.content})

            # Add tool use blocks (assistant messages)
            if msg.tool_calls:
                for tc in msg.tool_calls:
                    content.append({
                        "toolUse": {
                            "toolUseId": tc.id,
                            "name": tc.name,
                            "input": tc.input
                        }
                    })

            # Add tool results (user messages)
            if msg.tool_responses:
                for tr in msg.tool_responses:
                    content.append({
                        "toolResult": {
                            "toolUseId": tr.id,
                            "content": [{"text": tr.content}],
                            "status": "error" if tr.is_error else "success"
                        }
                    })

            if not content:
                raise ValueError(
                    f"Message with role '{msg.role}' has no content. "
                    "Each message must have content, tool_calls, or tool_responses."
                )

            bedrock_messages.append({
                "role": msg.role,
                "content": content
            })

        return bedrock_messages

    def _parse_tool_response(self, response: dict) -> ToolUseResult:
        """Parse Bedrock Converse response into ToolUseResult."""
        output = response.get("output", {}).get("message", {})
        bedrock_stop_reason = response.get("stopReason", "end_turn")

        logger.debug(f"Bedrock response stopReason: {bedrock_stop_reason}")

        text_parts = []
        tool_calls = []

        for block in output.get("content", []):
            if "text" in block:
                text_parts.append(block["text"])
            elif "toolUse" in block:
                tu = block["toolUse"]
                tool_calls.append(ToolCall(
                    id=tu["toolUseId"],
                    name=tu["name"],
                    input=tu.get("input", {})
                ))

        # Map Bedrock stopReason to normalized values
        stop_reason_map = {
            "end_turn": "end_turn",
            "tool_use": "tool_use",
            "max_tokens": "max_tokens",
            "stop_sequence": "end_turn",
            "guardrail_intervened": "end_turn",
            "content_filtered": "end_turn",
            "malformed_model_output": "end_turn",
            "malformed_tool_use": "end_turn",
            "model_context_window_exceeded": "max_tokens",
        }

        normalized_reason = stop_reason_map.get(bedrock_stop_reason, "end_turn")

        return ToolUseResult(
            stop_reason=normalized_reason,
            text="".join(text_parts) if text_parts else None,
            tool_calls=tool_calls
        )
