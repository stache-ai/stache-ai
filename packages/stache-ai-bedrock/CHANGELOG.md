# Changelog

All notable changes to stache-ai-bedrock will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-11-30

### Changed

- **The model picker is built from the account.** `list_models` uses ListFoundationModels and ListInferenceProfiles, drops LEGACY/EOL, embedding, guard and speech models, and keeps only models GetFoundationModelAvailability reports as callable. A model refused when called is hidden until the next refresh. The list is cached for an hour (5 minutes after an incomplete discovery) and falls back to a curated list (`global.` Claude profiles outside the US).
- Inference profiles: this region's geography first, then another geography, then `global.`. Fixes regions (ca-central-1, sa-east-1, us-gov, jp/au) where callable models were dropped.
- Control-plane calls use short timeouts (3s connect, 5s read, 2 attempts); discovery runs outside the cache lock, so an unreachable control plane cannot hang `/api/models`.
- Access errors include AWS's reason.

### Added

- `BEDROCK_MODEL_PROVIDERS` limits providers (default `anthropic,amazon,openai,meta,mistral,deepseek`; `*` for all). Names may be written as Bedrock reports them ("Mistral AI").

### Upgrading

- Requires stache-ai >= 0.3.6.
- The role needs `bedrock:ListFoundationModels`, `bedrock:ListInferenceProfiles` and `bedrock:GetFoundationModelAvailability` (see the README's IAM examples). Without them the picker falls back to the curated list.

## [0.2.0] - 2026-07-09

### Added

- Cohere Embed v4 support (`cohere.embed-v4:0`), alongside the existing v3
  path. Selection is entirely config-driven via `bedrock_embedding_model` -
  v3 and Titan code paths are unchanged. v4 uses the `embedding_types` +
  `output_dimension` (Matryoshka, 256/512/1024/1536) request schema and
  defaults `output_dimension` to 1024 to match the S3 Vectors index
  dimension. Response parsing handles both the `{"embeddings": {"float": [...]}}`
  and bare-list response shapes defensively.
- Note: the v4 model id and request/response schema were verified against
  published AWS Bedrock documentation as of 2026-07, not a live `invoke-model`
  call in this account - run a CLI smoke test against the real model before
  relying on this in production.

## [0.1.2] - 2026-01-16

### Changed

- LLM provider enhancements for structured output support

## [0.1.1] - 2026-01-10

### Fixed

- Minor fixes and improvements

## [0.1.0] - 2025-12-25

### Added

- Initial release
- Bedrock LLM provider for Stache AI (Claude models)
- Bedrock embedding provider (Cohere, Titan)
- Support for cross-region inference profiles
