"""Configuration management for Stache - Extensible provider architecture"""

from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application settings with support for multiple providers.

    Provider Selection:
        Provider names are strings that map to entry points. Available providers
        depend on which stache-ai-* packages are installed. Core provides:
        - LLM: none (no synthesis), fallback (local dev)
        - Embedding: fallback
        - VectorDB: (none built-in, requires plugin)
        - Namespace: sqlite
        - Reranker: simple

    MCP-Only Deployments:
        Set LLM_PROVIDER=none for search-only usage without synthesis.
        No LLM credentials or external dependencies required.

    Install additional providers:
        pip install stache-ai-bedrock  # Adds bedrock LLM and embedding
        pip install stache-ai-qdrant   # Adds qdrant vectordb
    """

    # ===== Provider Selection =====
    # String-based to support dynamic plugin discovery
    llm_provider: str = Field(
        default="none",
        description=(
            "LLM provider name (discovered via stache.llm entry points). "
            "Use 'none' for MCP-only deployments without synthesis. "
            "Use 'fallback' for local dev, or 'bedrock'/'ollama' for production."
        )
    )
    llm_model: str | None = None

    # ===== Ollama Configuration =====
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.2"
    ollama_embedding_model: str = "mxbai-embed-large"

    # ===== Ollama Robustness Configuration =====
    # Timeouts
    ollama_embedding_timeout: float = 90.0  # Increased for large batches
    ollama_llm_timeout: float = 120.0  # LLM generation timeout
    ollama_health_check_timeout: float = 5.0  # Health check timeout

    # Retry configuration
    ollama_max_retries: int = 3  # Max retry attempts
    ollama_retry_base_delay: float = 1.0  # Base delay for exponential backoff
    ollama_retry_max_delay: float = 10.0  # Cap retry delay

    # Parallel processing
    ollama_batch_size: int = 10  # Max concurrent embedding requests
    ollama_enable_parallel: bool = True  # Feature flag

    # Circuit breaker
    ollama_circuit_breaker_threshold: int = 15  # Failures before opening (increased for batch workloads)
    ollama_circuit_breaker_timeout: float = 60.0  # Recovery window (seconds)
    ollama_circuit_breaker_half_open_max_calls: int = 3  # Test calls in half-open state

    # Connection pool
    ollama_max_connections: int = 50  # Total connection limit
    ollama_max_keepalive_connections: int = 20  # Persistent connections
    ollama_keepalive_expiry: float = 30.0  # Seconds

    # ===== Fallback Provider Configuration =====
    fallback_primary: Literal["ollama", "openai", "anthropic"] = "ollama"
    fallback_secondary: Literal["ollama", "openai", "anthropic"] = "anthropic"

    # ===== Embedding Provider =====
    embedding_provider: str = Field(
        default="openai",
        description="Embedding provider name (discovered via stache.embeddings entry points)"
    )
    embedding_model: str | None = None
    embedding_dimension: int = 1536

    # ===== Embedding Fallback Configuration =====
    embedding_fallback_primary: Literal["ollama", "openai", "cohere", "mixedbread"] = "ollama"
    embedding_fallback_secondary: Literal["ollama", "openai", "cohere", "mixedbread"] = "mixedbread"

    # ===== Auto-split Embedding Configuration =====
    embedding_auto_split_enabled: bool = Field(
        default=True,
        description="Enable automatic splitting of oversized embedding chunks"
    )

    embedding_auto_split_max_depth: int = Field(
        default=4,
        ge=1,
        le=10,
        description="Maximum split recursion depth (4 = up to 16 sub-chunks)"
    )

    # ===== Vector Database Provider =====
    vectordb_provider: str = Field(
        default="qdrant",
        description="Vector database provider name (discovered via stache.vectordb entry points)"
    )

    # ===== Mixedbread Configuration =====
    mixedbread_api_key: str | None = None
    mixedbread_model: str = "mxbai-embed-large-v1"

    # Mixedbread resilience settings
    mixedbread_timeout: float = 60.0
    mixedbread_max_retries: int = 3
    mixedbread_retry_base_delay: float = 1.0
    mixedbread_retry_max_delay: float = 10.0
    mixedbread_circuit_breaker_threshold: int = 10
    mixedbread_circuit_breaker_timeout: float = 60.0
    mixedbread_circuit_breaker_half_open_max_calls: int = 3
    mixedbread_max_connections: int = 50
    mixedbread_max_keepalive_connections: int = 20
    mixedbread_keepalive_expiry: float = 30.0

    # ===== API Keys =====
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    cohere_api_key: str | None = None

    # ===== OpenAI Configuration =====
    openai_base_url: str | None = Field(
        default=None,
        description="OpenAI API base URL. Set to http://localhost:11434/v1 for Ollama."
    )
    openai_llm_model: str | None = Field(
        default=None,
        description="OpenAI LLM model name (e.g., gpt-4o, llama3.2 for Ollama)"
    )

    # ===== Qdrant Configuration =====
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str | None = None
    qdrant_collection: str = "stache"

    # ===== Namespace Configuration =====
    default_namespace: str | None = None  # Optional default namespace for multi-user setups
    namespace_provider: str = Field(
        default="sqlite",
        description="Namespace registry provider name (discovered via stache.namespace entry points)"
    )
    namespace_db_path: str = "data/namespaces.db"  # Path to SQLite database for namespaces

    # ===== Redis Configuration (for namespace provider) =====
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: str | None = None
    redis_db: int = 0  # Redis database number (0-15)

    # ===== MongoDB Configuration (for namespace and document index providers) =====
    mongodb_uri: str = "mongodb://localhost:27017"
    mongodb_database: str = "stache"
    mongodb_namespace_collection: str = "namespaces"
    mongodb_documents_collection: str = "documents"

    # ===== Pinecone Configuration =====
    pinecone_api_key: str | None = None
    pinecone_index: str = "stache"
    pinecone_namespace: str | None = None
    pinecone_cloud: str = "aws"
    pinecone_region: str = "us-east-1"

    # ===== Chroma Configuration =====
    chroma_collection: str = "stache"
    # For embedded mode (local)
    chroma_persist_directory: str | None = None  # Default: ./data/chroma
    # For client/server mode (HTTP)
    chroma_host: str | None = None  # e.g., "localhost" or "chroma.example.com"
    chroma_port: int = 8000
    chroma_ssl: bool = False
    chroma_api_key: str | None = None

    # ===== AWS Configuration =====
    aws_region: str = "us-east-1"

    # ===== S3 Vectors Configuration =====
    s3vectors_bucket: str | None = None  # Vector bucket name
    s3vectors_index: str = "stache"  # DEPRECATED: Use specific indexes below. Kept for backward compatibility.
    s3vectors_documents_index: str | None = None  # Index for document chunks
    s3vectors_summaries_index: str | None = None  # Index for document summaries
    s3vectors_insights_index: str | None = None  # Index for user insights

    # ===== DynamoDB Configuration =====
    dynamodb_namespace_table: str = "stache-namespaces"  # Table for namespace registry
    document_index_provider: str = Field(
        default="dynamodb",
        description="Document index provider name (discovered via stache.document_index entry points)"
    )
    dynamodb_documents_table: str = Field(default="stache-documents", description="DynamoDB table name for document index")

    # ===== Bedrock Configuration =====
    bedrock_llm_model: str = "anthropic.claude-3-5-sonnet-20241022-v2:0"
    bedrock_embedding_model: str = "amazon.titan-embed-text-v2:0"
    # Model picker: which Bedrock providers' models to offer (comma-separated
    # provider names, as Bedrock reports them or short: "Mistral AI" or
    # "mistral"; "*" or blank = every provider). The list itself comes from
    # the account; see stache_ai_bedrock/discovery.py.
    bedrock_model_providers: str = "anthropic,amazon,openai,meta,mistral,deepseek"

    # ===== Reranker Configuration =====
    reranker_provider: str = Field(
        default="simple",
        description="Reranker provider name (discovered via stache.reranker entry points)"
    )
    reranker_model: str = "qllama/bge-reranker-v2-m3"  # For Ollama reranker
    reranker_dedupe_threshold: float = 0.85  # For simple reranker: similarity threshold for deduplication

    # ===== Chunking Configuration =====
    # Available strategies: recursive, markdown, semantic, character, transcript
    default_chunking_strategy: Literal["recursive", "markdown", "semantic", "character", "transcript"] = "recursive"
    chunk_size: int = 2000  # Target size for content (before metadata prefix)
    chunk_overlap: int = 200  # Overlap between chunks for context continuity
    chunk_max_size: int = 2500  # Hard limit including metadata prefix
    chunk_metadata_reserve: int = 300  # Reserved space for prepended metadata (e.g., speaker, topic)

    # Max input text size for single ingest operation (before chunking)
    # Prevents abuse and memory issues. Set to 10MB to support large PDFs/documents.
    # Lambda has 6MB payload limit, so this protects against near-limit payloads.
    max_ingest_text_bytes: int = 10 * 1024 * 1024  # 10MB

    # ===== Middleware Configuration =====
    # Enrichment
    enrichment_enabled: bool = True
    enrichment_auto_detect: bool = True  # Auto-detect content type
    enrichment_plugins: list[str] | None = None  # Whitelist, None = all

    # Audio transcription (lazy loaded, optional dependency)
    whisper_model: str = "base"
    whisper_enabled: bool = False  # Must explicitly enable


    # AI Enrichment configuration
    ai_enrichment_enabled: bool = Field(
        default=True,
        description="Enable AI-powered metadata enrichment (requires plugin)"
    )
    ai_enrichment_model: str | None = Field(
        default=None,
        description="Model for AI enrichment (None = use default LLM model)"
    )
    ai_enrichment_max_tokens: int = 1024
    ai_enrichment_temperature: float = 0.0  # Deterministic for metadata

    # Post-ingest processing
    enable_summary_generation: bool = Field(
        default=True,
        description="Generate document summaries via PostIngestProcessor middleware"
    )

    concept_index_provider: str = Field(
        default="dynamodb",
        description="Concept index provider (dynamodb or mongodb, requires enterprise package)"
    )
    concept_similarity_threshold: float = Field(
        default=0.85,
        ge=0.0,
        le=1.0,
        description="Similarity threshold for concept deduplication"
    )

    # Middleware chain behavior
    middleware_default_on_error: Literal["allow", "reject", "skip"] = "reject"
    middleware_timeout_seconds: float | None = None  # Global default timeout

    # Observability
    middleware_log_level: str = "INFO"
    middleware_emit_metrics: bool = True

    # ===== Deduplication & Trash Settings =====
    dedup_enabled: bool = Field(
        default=True,
        description="Enable hash-based document deduplication"
    )

    soft_delete_enabled: bool = Field(
        default=True,
        description="Enable soft delete (trash/restore)"
    )

    trash_retention_days: int = Field(
        default=30,
        description="Days to retain documents in trash before auto-purge"
    )

    cleanup_job_enabled: bool = Field(
        default=True,
        description="Enable background cleanup worker"
    )

    trash_purge_enabled: bool = Field(
        default=True,
        description="Enable scheduled trash purge job"
    )

    # ===== Client discovery (GET /api/client-config) =====
    # Public, non-secret settings that native clients (the Android app) read so a
    # user only has to enter the server URL. Nothing here may be a secret: the
    # route is unauthenticated by design.
    client_auth_provider: Literal["none", "apikey", "cognito"] | None = Field(
        default=None,
        description="Auth a client must use: none | apikey | cognito. Unset = "
                    "cognito when CLIENT_COGNITO_DOMAIN and CLIENT_COGNITO_CLIENT_ID "
                    "are set, otherwise none."
    )
    client_cognito_domain: str | None = Field(
        default=None,
        description="Cognito Hosted UI domain for native clients, e.g. "
                    "myapp.auth.us-east-1.amazoncognito.com (no scheme)"
    )
    client_cognito_client_id: str | None = Field(
        default=None,
        description="Cognito app client for native clients: a public, code-flow-only "
                    "client with stache://auth as its callback (not the web client)"
    )
    client_cognito_scopes: str = Field(
        default="openid email profile",
        description="Space-separated OAuth scopes; must include openid (the API "
                    "authorizer validates the id token)"
    )
    client_api_url: str | None = Field(
        default=None,
        description="Canonical API base URL to advertise; unset = clients keep the "
                    "URL they fetched this config from"
    )
    client_display_name: str | None = Field(
        default=None,
        description="Friendly server name shown in clients"
    )
    client_account_url: str | None = Field(
        default=None,
        description="Optional https page where a user creates or manages their "
                    "account/workspace (e.g. a hosted signup portal). Clients "
                    "send a signed-in user with no workspace (403) there"
    )

    @field_validator("client_auth_provider", mode="before")
    @classmethod
    def _normalize_client_auth_provider(cls, v):
        # An empty or mis-cased env value (CLIENT_AUTH_PROVIDER= or "Cognito")
        # must not stop the API from starting: blank means unset.
        if isinstance(v, str):
            v = v.strip().lower()
            return v or None
        return v

    @field_validator("client_cognito_domain", "client_cognito_client_id", "client_api_url",
                     "client_display_name", "client_account_url", mode="before")
    @classmethod
    def _blank_client_value_is_unset(cls, v):
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v

    # ===== Identity =====
    principal_extractor: str = Field(
        default="apigateway",
        description="Principal extractor: apigateway (default) or an installed "
                    "stache.principal_extractor entry point. Non-default values "
                    "are fail-closed: load failure aborts startup."
    )
    authorization_provider: str | None = Field(
        default=None,
        description="Authorization provider: unset or 'allow-all' (default, no "
                    "enforcement) or an installed stache.authorizer entry point. "
                    "Non-default values are fail-closed: load failure aborts "
                    "startup instead of degrading to allow-all."
    )

    # ===== Ingestion Backbone (sync tier built in; async providers are
    # plugin-registered via entry points and carry their own settings) =====
    ingest_queue_provider: str = Field(
        default="inline",
        description="Ingestion queue provider: inline | plugin-registered async queue"
    )
    ingest_producer_drops_enabled: bool = Field(
        default=False,
        description="Accept raw S3 producer drops (objects landing in the "
                    "originals bucket without a pre-created job). Secure-by-"
                    "default OFF: this path has no per-request authorization "
                    "seam (the bucket policy is its only auth boundary), so it "
                    "is opt-in. Enable it only in deployments that trust every "
                    "writer to the originals bucket."
    )
    ingest_jobstore_provider: str = Field(
        default="ephemeral",
        description="Ingestion job store: ephemeral | sqlite | plugin-registered durable store"
    )
    ingest_blob_provider: str = Field(
        default="null",
        description="Original blob retention: null | filesystem | plugin-registered object store"
    )
    ingest_intake_provider: str = Field(
        default="inline",
        description="Intake provider: inline | plugin-registered presigned-upload intake"
    )
    ingest_notifier_provider: str = Field(
        default="null",
        description="Job event notifier: null | plugin-registered event bus"
    )
    ingest_blob_root: str = "/tmp/stache-originals"
    ingest_jobstore_sqlite_path: str = "/tmp/stache-jobs.db"
    ingest_blob_download_expiry: int = Field(
        default=300, ge=1,
        description="Lifetime (seconds) of a presigned original-download URL"
    )
    ingest_reaper_stuck_minutes: int = Field(
        default=30, ge=1, description="Mark processing jobs older than this as failed"
    )

    # ===== Ingestion Backbone (wait-mode) =====
    ingest_wait_default_timeout: float = Field(
        default=25.0,
        description="Max seconds /api/capture blocks for a terminal job (keep below the HTTP gateway timeout)"
    )
    ingest_wait_poll_interval: float = Field(
        default=0.5, description="Seconds between JobStore polls in wait-mode"
    )

    # ===== Application Settings =====
    log_level: str = "info"
    upload_dir: str = "uploads"
    queue_dir: str = "/data/queue"  # Shared directory for pending uploads from dropbox

    class Config:
        env_file = ".env"
        case_sensitive = False
        extra = "ignore"  # Ignore unknown fields from .env to handle old config variables

    def get_llm_model(self) -> str:
        """Get LLM model name based on provider"""
        if self.llm_model:
            return self.llm_model

        defaults = {
            "anthropic": "claude-3-7-sonnet-20250219",
            "openai": "gpt-4-turbo-preview",
            "ollama": self.ollama_model,
            "bedrock": self.bedrock_llm_model,
            "fallback": self.ollama_model,  # Primary model for fallback
        }
        return defaults.get(self.llm_provider, "claude-3-7-sonnet-20250219")

    def get_embedding_model(self) -> str:
        """Get embedding model name based on provider"""
        if self.embedding_model:
            return self.embedding_model

        defaults = {
            "openai": "text-embedding-3-small",
            "cohere": "embed-english-v3.0",
            "ollama": self.ollama_embedding_model,
            "mixedbread": self.mixedbread_model,
            "bedrock": self.bedrock_embedding_model,
            "fallback": self.ollama_embedding_model,  # Primary model for fallback
        }
        return defaults.get(self.embedding_provider, "text-embedding-3-small")

    def get_embedding_dimensions(self) -> int:
        """Get embedding dimensions based on provider/model"""
        dimension_map = {
            "openai": {
                "text-embedding-3-small": 1536,
                "text-embedding-3-large": 3072,
            },
            "cohere": {
                "embed-english-v3.0": 1024,
            },
            "ollama": {
                "mxbai-embed-large": 1024,
                "nomic-embed-text": 768,
                "all-minilm": 384,
                "snowflake-arctic-embed": 1024,
                "bge-large": 1024,
                "bge-m3": 1024,
            },
            "mixedbread": {
                "mxbai-embed-large-v1": 1024,
                "deepset-mxbai-embed-de-large-v1": 1024,
                "mxbai-embed-2d-large-v1": 1024,
            },
            "bedrock": {
                "amazon.titan-embed-text-v1": 1536,
                "amazon.titan-embed-text-v2:0": 1024,
                "cohere.embed-english-v3": 1024,
                "cohere.embed-multilingual-v3": 1024,
            },
        }

        # For fallback, use primary provider's dimensions
        provider = self.embedding_provider
        if provider == "fallback":
            provider = self.embedding_fallback_primary

        provider_models = dimension_map.get(provider, {})
        model = self.get_embedding_model()
        return provider_models.get(model, self.embedding_dimension)

    def validate_aws_config(self) -> None:
        """Validate AWS-specific configuration when AWS providers are selected

        Raises:
            ValueError: If required AWS settings are missing for selected providers
        """
        errors = []

        # Check S3 Vectors configuration
        if self.vectordb_provider == "s3vectors":
            if not self.s3vectors_bucket:
                errors.append(
                    "S3VECTORS_BUCKET environment variable is required when vectordb_provider='s3vectors'"
                )

        # Check DynamoDB configuration
        if self.namespace_provider == "dynamodb":
            if not self.dynamodb_namespace_table:
                errors.append(
                    "DYNAMODB_NAMESPACE_TABLE environment variable is required when namespace_provider='dynamodb'"
                )

        # Check Bedrock configuration
        if self.llm_provider == "bedrock" or self.embedding_provider == "bedrock":
            if not self.aws_region:
                errors.append(
                    "AWS_REGION environment variable is required when using Bedrock providers"
                )

        if errors:
            raise ValueError(
                "AWS configuration validation failed:\n  - " + "\n  - ".join(errors)
            )


# Global settings instance
settings = Settings()
