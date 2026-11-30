"""
RAG Pipeline - Using Factory Pattern

Extensible RAG pipeline using the factory pattern.
Allows swapping providers via configuration without code changes.
"""

import asyncio
import logging
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from stache_ai.middleware.context import RequestContext

import stache_ai.chunking.strategies  # noqa

# Auto-register providers
import stache_ai.providers.embeddings  # noqa
import stache_ai.providers.llm  # noqa
import stache_ai.providers.vectordb  # noqa
from stache_ai.chunking import ChunkingStrategyFactory
from stache_ai.config import Settings, settings
from stache_ai.providers import (
    DocumentIndexProviderFactory,
    EmbeddingProviderFactory,
    LLMProviderFactory,
    RerankerProviderFactory,
    S3VectorsProviderFactory,
    VectorDBProviderFactory,
)
from stache_ai.rag.embedding_resilience import (
    AutoSplitEmbeddingWrapper,
    BedrockErrorClassifier,
    OllamaErrorClassifier,
)
from stache_ai.types import EmptyExtractionError, IngestionResult, IngestionAction
from stache_ai.utils.hashing import compute_hash_async

logger = logging.getLogger(__name__)


def _make_progress_emitter(progress_callback):
    """Build a monotonic 0-100 progress emitter for an ingest method.

    Returns a ``_emit(percent)`` closure that:
    - does nothing (zero overhead) when ``progress_callback`` is None -- the
      CLI/test/default path never pays for progress;
    - clamps to [0, 100] and only forwards a STRICTLY increasing integer, so the
      reported percent can never go backwards even if callers emit out of order;
    - swallows any exception the callback raises (logged at debug) so a broken
      progress hook can never break an ingest.
    """
    last = -1

    def _emit(percent) -> None:
        nonlocal last
        if progress_callback is None:
            return
        p = max(0, min(100, int(percent)))
        if p <= last:
            return
        last = p
        try:
            progress_callback(p)
        except Exception:
            logger.debug("progress_callback raised; ignoring", exc_info=True)

    return _emit


def _original_blob_ref(context) -> tuple[str | None, str | None]:
    """Recover (blob_key, content_type) for the retained original from the
    ingestion job the worker placed on ``context.custom["ingest_job"]``.

    Returns (None, None) for callers with no ingest job in context (e.g. direct
    CLI/pipeline ingestion) or when no original blob was retained (pasted text
    keeps ``blob_key`` None). The download endpoint treats a missing blob_key as
    "no original available".
    """
    job = None
    if context is not None and getattr(context, "custom", None):
        job = context.custom.get("ingest_job")
    if job is None:
        return None, None
    return getattr(job, "blob_key", None), getattr(job, "content_type", None)


def _persist_extracted_text(context, text: "str | None") -> "str | None":
    """Store the full extracted/plain text in the blob store and return its key.

    The GET chunks endpoint used to rebuild a document's text by joining the
    stored chunks with ``"\\n\\n"``; with ``chunk_overlap`` set, adjacent chunks
    repeat ~100 chars, so that join DUPLICATES every overlap region and injects
    spurious breaks. Instead we persist the exact text that was chunked, once, at
    ingest, and serve THAT (reconstructed_text, ``?format=text``).

    The bytes live in the blob store (S3), never as a DynamoDB attribute: the
    record keeps only a short ``text_blob_key``. A big document's text as an
    attribute would make every metadata read pay RCU on the full item and could
    exceed DynamoDB's 400KB item cap.

    Reads the ingestion job + blob store the worker placed on
    ``context.custom``. Returns None (reader then falls back to the chunk join)
    when either is absent -- e.g. direct CLI/pipeline ingestion with no worker --
    or when persistence fails, so a blob-store hiccup never fails an ingest.
    """
    custom = getattr(context, "custom", None) or {}
    job = custom.get("ingest_job")
    blobstore = custom.get("blobstore")
    if job is None or blobstore is None or not text:
        return None
    # Only persist when the store DURABLY retrieves what it stored. The null tier
    # (default OSS) returns a key from put() but keeps nothing, so recording a
    # text_blob_key would violate the "stored only when retained" contract and
    # make every later get() raise. When it can't retain, return None so
    # reconstructed_text falls back to the chunk join and the download 404s.
    if "blob_read" not in getattr(blobstore, "capabilities", set()):
        return None
    try:
        original_key = getattr(job, "blob_key", None)
        if original_key and blobstore.parse_job_id(f"{original_key}.text") == job.job_id:
            # A file was extracted: the original blob is the binary source, so
            # the text goes in a sibling blob. A ".text" SUFFIX on the original
            # key (not a new top-level key) keeps the SAME job_id under
            # parse_job_id, so an async object-created event for it resolves to
            # the already-terminal job and no-ops instead of spawning a duplicate.
            #
            # Guarded by the round-trip check: for a PRODUCER-DROP job the
            # blob_key is the producer's arbitrary key and job_id is a fresh
            # uuid, so the sibling key would parse to the WRONG job -> the S3
            # re-trigger mints a NEW producer job (junk doc + ``{key}.text.text``)
            # in an unbounded loop. When it doesn't round-trip we mint a
            # job-scoped key below instead (parses back to THIS job, whose
            # non-UPLOADING status makes the re-trigger a no-op).
            text_key = f"{original_key}.text"
        else:
            # No round-trippable original: either a pasted-text ingest (no binary
            # original) or a producer-drop whose sibling key parses to the wrong
            # job. Mint a job-scoped key via the blob store's own make_key so any
            # deployment key prefix is applied and parse_job_id round-trips to
            # THIS job (a re-trigger then resolves to the terminal job and no-ops).
            text_key = blobstore.make_key(
                job.job_id, "extracted.txt", principal=custom.get("principal"))
        blobstore.put(
            text_key,
            text.encode("utf-8"),
            {"filename": getattr(job, "filename", "text"), "namespace": job.namespace},
        )
        return text_key
    except Exception:
        logger.warning(
            "Failed to persist extracted text blob; reconstructed_text will fall "
            "back to the chunk join", exc_info=True)
        return None


#: ``context.custom`` key: byte size of the uploaded file on the ingest_file
#: path (guards may cap on it; the text they see is only what was extracted).
SOURCE_FILE_BYTES_KEY = "ingest.source_file_bytes"


class _IngestionSkipped(Exception):
    """Internal marker handed to ErrorProcessors when an ingestion returns a
    SKIP (deduplication / guard block) instead of raising.

    The exception path runs the ErrorProcessor cleanup seam so guards can
    release anything they reserved; a normal SKIP return does not. Passing this
    marker to the same seam on the SKIP path gives guards the symmetric release
    hook. It is never propagated to callers.
    """


# Auto-select chunking strategy based on file extension
CHUNKING_BY_EXTENSION = {
    'docx': 'hierarchical',
    'pdf': 'hierarchical',
    'pptx': 'hierarchical',
    'xlsx': 'hierarchical',
    'md': 'markdown',
    'markdown': 'markdown',
    'txt': 'recursive',
    'vtt': 'transcript',
    'srt': 'transcript',
    'epub': 'hierarchical',
}


def get_chunking_strategy_for_file(filename: str) -> str:
    """
    Get the best chunking strategy for a file based on extension.

    Args:
        filename: Name of the file

    Returns:
        Chunking strategy name (hierarchical, markdown, recursive, transcript)
    """
    ext = Path(filename).suffix.lower().lstrip('.')
    return CHUNKING_BY_EXTENSION.get(ext, 'recursive')


class RAGPipeline:
    """
    Extensible RAG pipeline using factory pattern

    Supports:
    - Multiple embedding providers (OpenAI, Cohere, etc.)
    - Multiple LLM providers (Anthropic, OpenAI, etc.)
    - Multiple vector DBs (Qdrant, Pinecone, Chroma, etc.)
    - Swappable via environment variables
    """

    def __init__(self, config: Settings | None = None):
        self.config = config or settings
        self._embedding_provider = None
        self._llm_provider = None
        self._vectordb_provider = None
        self._reranker_provider = None
        self._reranker_initialized = False
        self._document_index_provider = None
        self._documents_provider = None
        self._summaries_provider = None
        self._insights_provider = None
        self._concept_index = None
        # Middleware
        self._enrichers = None
        self._chunk_observers = None
        self._postingest_processors = None
        self._query_processors = None
        self._result_processors = None
        self._delete_observers = None
        self._ingest_guards = None  # NEW: Run before enrichers
        self._error_processors = None  # NEW: Run on ingestion failure
        # Thread-safe locks for middleware lazy initialization
        self._enrichers_lock = threading.Lock()
        self._chunk_observers_lock = threading.Lock()
        self._postingest_processors_lock = threading.Lock()
        self._query_processors_lock = threading.Lock()
        self._result_processors_lock = threading.Lock()
        self._delete_observers_lock = threading.Lock()
        self._ingest_guards_lock = threading.Lock()  # NEW
        self._error_processors_lock = threading.Lock()  # NEW

    @property
    def embedding_provider(self):
        """Lazy-load embedding provider"""
        if self._embedding_provider is None:
            self._embedding_provider = EmbeddingProviderFactory.create(self.config)
            logger.info(f"Initialized embedding provider: {self._embedding_provider.get_name()}")
        return self._embedding_provider

    @property
    def llm_provider(self):
        """Lazy-load LLM provider"""
        if self._llm_provider is None:
            self._llm_provider = LLMProviderFactory.create(self.config)
            logger.info(f"Initialized LLM provider: {self._llm_provider.get_name()}")
        return self._llm_provider

    @property
    def vectordb_provider(self):
        """Lazy-load vector DB provider"""
        if self._vectordb_provider is None:
            self._vectordb_provider = VectorDBProviderFactory.create(self.config)
            logger.info(f"Initialized vector DB provider: {self._vectordb_provider.get_name()}")
        return self._vectordb_provider

    @property
    def documents_provider(self):
        """Lazy-load documents vector DB provider (S3Vectors if available, else fallback to vectordb_provider)"""
        if self._documents_provider is None:
            if self.config.vectordb_provider == "s3vectors":
                self._documents_provider = S3VectorsProviderFactory.get_provider(self.config, "documents")
                logger.info(f"Initialized documents provider: {self._documents_provider.get_name()}")
            else:
                self._documents_provider = self.vectordb_provider
        return self._documents_provider

    @property
    def summaries_provider(self):
        """Lazy-load summaries vector DB provider (S3Vectors if available, else fallback to vectordb_provider)"""
        if self._summaries_provider is None:
            if self.config.vectordb_provider == "s3vectors":
                self._summaries_provider = S3VectorsProviderFactory.get_provider(self.config, "summaries")
                logger.info(f"Initialized summaries provider: {self._summaries_provider.get_name()}")
            else:
                self._summaries_provider = self.vectordb_provider
        return self._summaries_provider

    @property
    def insights_provider(self):
        """Lazy-load insights vector DB provider (S3Vectors if available, else fallback to vectordb_provider)"""
        if self._insights_provider is None:
            if self.config.vectordb_provider == "s3vectors":
                self._insights_provider = S3VectorsProviderFactory.get_provider(self.config, "insights")
                logger.info(f"Initialized insights provider: {self._insights_provider.get_name()}")
            else:
                self._insights_provider = self.vectordb_provider
        return self._insights_provider

    @property
    def reranker_provider(self):
        """Lazy-load reranker provider (can be None if disabled)"""
        if not self._reranker_initialized:
            self._reranker_provider = RerankerProviderFactory.create(self.config)
            self._reranker_initialized = True
            if self._reranker_provider:
                logger.info(f"Initialized reranker provider: {self._reranker_provider.get_name()}")
        return self._reranker_provider

    @property
    def document_index_provider(self):
        """Lazy-load document index provider"""
        if self._document_index_provider is None:
            self._document_index_provider = DocumentIndexProviderFactory.create(self.config)
            logger.info(f"Initialized document index provider: {self._document_index_provider.get_name()}")
        return self._document_index_provider

    @property
    def namespace_provider(self):
        """Lazy-load namespace provider for organization suggestions."""
        if not hasattr(self, "_namespace_provider_instance"):
            from stache_ai.providers import NamespaceProviderFactory
            self._namespace_provider_instance = NamespaceProviderFactory.create(self.config)
            logger.info(f"Initialized namespace provider: {self._namespace_provider_instance.get_name()}")
        return self._namespace_provider_instance

    def _get_namespace_provider(self):
        """Get namespace provider, or None only when none is configured.

        FAIL-CLOSED: a provider that is configured but cannot be built must
        raise, not silently disappear — namespace scoping may be a security
        control in some deployments.
        """
        if not getattr(self.config, "namespace_provider", None):
            return None
        return self.namespace_provider

    @property
    def concept_index(self):
        """Lazy-load the concept index provider (optional enterprise add-on).

        Concept extraction is a post-ingest enhancement — it must never fail the
        primary ingest. Returns None (never raises) when concepts are unavailable:
        - Enterprise package not installed: expected, silent.
        - Installed but unresolvable (unconfigured table, missing IAM, transient
          error): unexpected — logged at ERROR so a broken setup is visible, not silent.
        """
        if self._concept_index is None:
            try:
                from stache_ai_enterprise_common import get_concept_index
            except ImportError:
                return None  # Enterprise not installed — concepts are optional
            try:
                self._concept_index = get_concept_index(self.config)
            except Exception as e:
                logger.error(
                    f"Concept index unavailable — concept extraction will be SKIPPED "
                    f"for this ingest (enterprise package is installed but the concept "
                    f"index could not be resolved): {e}"
                )
        return self._concept_index

    @property
    def enrichers(self):
        """Lazy-load enrichment middleware"""
        if self._enrichers is None:
            with self._enrichers_lock:
                if self._enrichers is None:  # Double-check pattern
                    from stache_ai.providers.plugin_loader import get_providers
                    enricher_classes = get_providers('enrichment')
                    # Try instantiating with config, fall back to no-args for compatibility
                    self._enrichers = []
                    for cls in enricher_classes.values():
                        try:
                            self._enrichers.append(cls(self.config))
                        except TypeError:
                            # Middleware doesn't accept config
                            self._enrichers.append(cls())
                    # Sort by phase (extract -> transform -> enrich), then by priority
                    phase_order = {'extract': 0, 'transform': 1, 'enrich': 2}
                    self._enrichers.sort(key=lambda e: (phase_order.get(e.phase, 2), e.priority))
                    logger.info(f"Loaded {len(self._enrichers)} enrichers")
        return self._enrichers

    @property
    def chunk_observers(self):
        """Lazy-load chunk observer middleware"""
        if self._chunk_observers is None:
            with self._chunk_observers_lock:
                if self._chunk_observers is None:  # Double-check pattern
                    from stache_ai.providers.plugin_loader import get_providers
                    observer_classes = get_providers('chunk_observer')
                    self._chunk_observers = []
                    for cls in observer_classes.values():
                        try:
                            self._chunk_observers.append(cls(self.config))
                        except TypeError:
                            self._chunk_observers.append(cls())
                    self._chunk_observers.sort(key=lambda o: o.priority)
                    logger.info(f"Loaded {len(self._chunk_observers)} chunk observers")
        return self._chunk_observers

    @property
    def postingest_processors(self):
        """Lazy-load post-ingest processor middleware"""
        if self._postingest_processors is None:
            with self._postingest_processors_lock:
                if self._postingest_processors is None:  # Double-check pattern
                    from stache_ai.providers.plugin_loader import get_providers
                    processor_classes = get_providers('postingest_processor')
                    self._postingest_processors = []
                    for cls in processor_classes.values():
                        try:
                            self._postingest_processors.append(cls(self.config))
                        except TypeError:
                            self._postingest_processors.append(cls())
                    self._postingest_processors.sort(key=lambda p: p.priority)
                    logger.info(f"Loaded {len(self._postingest_processors)} post-ingest processors")
        return self._postingest_processors

    @property
    def query_processors(self):
        """Lazy-load query processor middleware"""
        if self._query_processors is None:
            with self._query_processors_lock:
                if self._query_processors is None:  # Double-check pattern
                    from stache_ai.providers.plugin_loader import get_providers
                    processor_classes = get_providers('query_processor')
                    self._query_processors = []
                    for cls in processor_classes.values():
                        try:
                            self._query_processors.append(cls(self.config))
                        except TypeError:
                            self._query_processors.append(cls())
                    self._query_processors.sort(key=lambda p: p.priority)
                    logger.info(f"Loaded {len(self._query_processors)} query processors")
        return self._query_processors

    @property
    def result_processors(self):
        """Lazy-load result processor middleware"""
        if self._result_processors is None:
            with self._result_processors_lock:
                if self._result_processors is None:  # Double-check pattern
                    from stache_ai.providers.plugin_loader import get_providers
                    processor_classes = get_providers('result_processor')
                    self._result_processors = []
                    for cls in processor_classes.values():
                        try:
                            self._result_processors.append(cls(self.config))
                        except TypeError:
                            self._result_processors.append(cls())
                    self._result_processors.sort(key=lambda p: p.priority)
                    logger.info(f"Loaded {len(self._result_processors)} result processors")
        return self._result_processors

    @property
    def delete_observers(self):
        """Lazy-load delete observer middleware"""
        if self._delete_observers is None:
            with self._delete_observers_lock:
                if self._delete_observers is None:  # Double-check pattern
                    from stache_ai.providers.plugin_loader import get_providers
                    observer_classes = get_providers('delete_observer')
                    self._delete_observers = []
                    for cls in observer_classes.values():
                        try:
                            self._delete_observers.append(cls(self.config))
                        except TypeError:
                            self._delete_observers.append(cls())
                    self._delete_observers.sort(key=lambda o: o.priority)
                    logger.info(f"Loaded {len(self._delete_observers)} delete observers")
        return self._delete_observers

    @property
    def ingest_guards(self):
        """Lazy-load ingest guard middleware (runs before enrichers)"""
        if self._ingest_guards is None:
            with self._ingest_guards_lock:
                if self._ingest_guards is None:  # Double-check pattern
                    from stache_ai.providers.plugin_loader import get_providers
                    guard_classes = get_providers('ingest_guard')
                    self._ingest_guards = []
                    for cls in guard_classes.values():
                        try:
                            self._ingest_guards.append(cls(self.config))
                        except TypeError:
                            self._ingest_guards.append(cls())
                    self._ingest_guards.sort(key=lambda g: g.priority)
                    logger.info(f"Loaded {len(self._ingest_guards)} ingest guards")
        return self._ingest_guards

    @property
    def error_processors(self):
        """Lazy-load error processor middleware (runs on ingestion failure)"""
        if self._error_processors is None:
            with self._error_processors_lock:
                if self._error_processors is None:  # Double-check pattern
                    from stache_ai.providers.plugin_loader import get_providers
                    processor_classes = get_providers('error_processor')
                    self._error_processors = []
                    for cls in processor_classes.values():
                        try:
                            self._error_processors.append(cls(self.config))
                        except TypeError:
                            self._error_processors.append(cls())
                    self._error_processors.sort(key=lambda p: p.priority)
                    logger.info(f"Loaded {len(self._error_processors)} error processors")
        return self._error_processors

    async def _run_error_processors(
        self,
        exception: Exception,
        context: "RequestContext",
        partial_state: dict[str, Any],
    ) -> None:
        """Run the ErrorProcessor cleanup seam (best-effort, never raises).

        Shared by the exception path and the SKIP-return paths so guards can
        release reserved state symmetrically. A failing processor is logged but
        does not block the others (mirrors the exception-path contract).
        """
        for error_processor in self.error_processors:
            try:
                error_result = await error_processor.on_error(exception, context, partial_state)
                if error_result.handled:
                    logger.info(
                        f"Error handled by processor: {error_processor.__class__.__name__}",
                        extra=error_result.metadata or {}
                    )
            except Exception as handler_error:
                # Log but don't block other processors
                logger.error(
                    f"Error processor {error_processor.__class__.__name__} failed: {handler_error}",
                    exc_info=True
                )

    async def _apply_ingest_guards(
        self,
        content: str,
        metadata: dict[str, Any],
        context: "RequestContext",
    ) -> None:
        """Run the ingest-guard seam for operations that store a vector.

        Used by paths (e.g. insights) that persist a vector like ingest but do
        not carry ingest's deduplication/SKIP machinery. Mirrors ingest_text's
        guard invocation: allow-metadata is merged in place, a guard exception
        honors ``on_error`` (re-raised when ``on_error='reject'`` so a
        LimitExceededError/ForbiddenError raised by a guard reaches the route
        unchanged), and a ``reject`` GuardResult blocks the operation.
        """
        for guard in self.ingest_guards:
            try:
                guard_result = await guard.validate(content, metadata, context)
            except Exception as e:
                if guard.on_error == "reject":
                    logger.error(f"Guard {guard.__class__.__name__} failed: {e}")
                    raise
                logger.warning(f"Guard {guard.__class__.__name__} failed (continuing): {e}")
                continue

            if guard_result.action == "reject":
                logger.info(
                    f"Operation blocked by guard: {guard.__class__.__name__}",
                    extra={"reason": guard_result.reason}
                )
                from stache_ai.middleware.chain import MiddlewareRejection
                raise MiddlewareRejection(guard.__class__.__name__, guard_result.reason)

            if guard_result.metadata:
                metadata.update(guard_result.metadata)

    # ------------------------------------------------------------------
    # Ingest lifecycle shared by ingest_text and ingest_file: guards and
    # identifier reservation before any AI work, completion on success,
    # cleanup on failure.
    # ------------------------------------------------------------------

    @staticmethod
    def _skip_state(metadata, doc_id, ns) -> dict[str, Any]:
        return {"metadata": metadata, "doc_id": doc_id, "namespace": ns,
                "vectors_inserted": False, "chunk_ids": []}

    def _identifier_kwargs(self, metadata: dict[str, Any], ns: str, content_hash: str) -> dict[str, Any]:
        return {"content_hash": content_hash, "filename": metadata.get("filename", "text"),
                "namespace": ns, "source_path": metadata.get("source_path")}

    def _identifier_holder_is_gone(self, existing: dict[str, Any], ns: str, context) -> bool:
        """True when a completed reservation points at a document that is no
        longer active (deleted, in trash, or purged), so it may be taken over.

        Reservations are released only on a failed ingest, never on delete, so
        without this a deleted file could never be uploaded again.
        """
        try:
            doc = self.document_index_provider.get_document(
                existing["doc_id"], existing.get("namespace") or ns, context=context)
        except Exception:
            logger.warning("identifier holder lookup failed; treating as present", exc_info=True)
            return False
        return not doc or doc.get("status", "active") != "active"

    async def _guard_and_reserve(
        self,
        text: str,
        metadata: dict[str, Any],
        ns: str,
        doc_id: str,
        context: "RequestContext",
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Run the ingest guards, then reserve the dedup identifier.

        Returns ``(skip_result, previous_doc_id)``. ``skip_result`` is the SKIP
        result dict to return when a guard rejects or the content is a
        duplicate, else None. ``metadata`` is updated in place (content_hash,
        and _previous_doc_id/_deleted_at_ms on a REINGEST_VERSION).

        A guard that raises runs the ErrorProcessor seam before the error
        propagates, so an earlier guard's side effects are undone: a quota
        reservation is released, and an old version the dedup guard already
        moved to trash is restored.
        """
        # Step 1: Run IngestGuards (pre-enrichment validation including dedup)
        previous_doc_id = None
        for guard in self.ingest_guards:
            try:
                guard_result = await guard.validate(text, metadata, context)
            except Exception as e:
                if guard.on_error == "reject":
                    logger.error(f"Guard {guard.__class__.__name__} failed: {e}")
                    await self._run_error_processors(e, context, self._skip_state(metadata, doc_id, ns))
                    raise
                logger.warning(f"Guard {guard.__class__.__name__} failed (continuing): {e}")
                continue

            if guard_result.action == "reject":
                logger.info(
                    f"Ingestion blocked by guard: {guard.__class__.__name__}",
                    extra={"reason": guard_result.reason}
                )
                # SKIP is a normal return, not an exception, so it would bypass
                # the ErrorProcessor cleanup seam. Run it here so any guard that
                # reserved state before this reject gets the same release hook
                # it gets on the exception path.
                await self._run_error_processors(
                    _IngestionSkipped(guard_result.reason or "blocked by guard"),
                    context,
                    self._skip_state(metadata, doc_id, ns),
                )
                return IngestionResult(
                    action=IngestionAction.SKIP,
                    doc_id=guard_result.metadata.get("existing_doc_id", doc_id) if guard_result.metadata else doc_id,
                    namespace=ns,
                    chunks_created=0,
                    reason=guard_result.reason or "blocked by guard",
                    content_hash=guard_result.metadata.get("content_hash", "") if guard_result.metadata else "",
                ).to_dict(), None

            # Merge guard metadata (including content_hash, _reingest_version)
            if guard_result.metadata:
                metadata.update(guard_result.metadata)
                if guard_result.metadata.get("_reingest_version"):
                    previous_doc_id = guard_result.metadata.get("_previous_doc_id")

        # Step 2: Reserve identifier (atomic, prevents race conditions)
        content_hash = metadata.get("content_hash")  # Attached by DeduplicationGuard
        if self.config.dedup_enabled and self.document_index_provider and content_hash:
            # For REINGEST_VERSION, don't reserve (identifier already exists for old version)
            if not metadata.get("_reingest_version"):
                ident = self._identifier_kwargs(metadata, ns, content_hash)

                def reserve() -> bool:
                    return self.document_index_provider.reserve_identifier(
                        doc_id=doc_id,
                        file_size=metadata.get("file_size"),
                        file_modified_at=metadata.get("file_modified_at"),
                        context=context,
                        **ident,
                    )

                reserved = reserve()
                existing = None
                if not reserved:
                    existing = self.document_index_provider.get_document_by_identifier(
                        context=context, **ident)
                    if existing and self._identifier_holder_is_gone(existing, ns, context):
                        # The earlier copy was deleted: take the identifier over.
                        logger.info("Reclaiming identifier of deleted document",
                                    extra={"previous_doc_id": existing["doc_id"], "namespace": ns})
                        try:
                            self.document_index_provider.release_identifier(context=context, **ident)
                        except Exception:
                            logger.warning("release of stale identifier failed", exc_info=True)
                        reserved = reserve()
                        existing = None if reserved else self.document_index_provider.get_document_by_identifier(
                            context=context, **ident)

                if not reserved and existing:
                    # Dedup SKIP is a normal return, not an exception, so it
                    # would bypass the ErrorProcessor cleanup seam. Run it here
                    # so any guard that reserved state (before Step 2 detected
                    # the duplicate) gets the same release hook it gets on the
                    # exception path.
                    await self._run_error_processors(
                        _IngestionSkipped("duplicate detected during reservation"),
                        context,
                        self._skip_state(metadata, doc_id, ns),
                    )
                    return IngestionResult(
                        action=IngestionAction.SKIP,
                        doc_id=existing["doc_id"],
                        namespace=ns,
                        chunks_created=0,
                        reason="duplicate detected during reservation",
                        content_hash=content_hash,
                    ).to_dict(), None

        # Clean up internal metadata flags (before enrichers see them)
        metadata.pop("_reingest_version", None)
        deleted_at_ms = metadata.pop("_deleted_at_ms", None)  # Save for error recovery
        if previous_doc_id:
            # Store in metadata for error recovery but don't pass to enrichers
            metadata["_previous_doc_id"] = previous_doc_id
            metadata["_deleted_at_ms"] = deleted_at_ms
        return None, previous_doc_id

    def _complete_reservation(self, metadata, ns, doc_id, chunk_ids, content_hash, previous_doc_id, context) -> None:
        """Mark the identifier reservation complete (not for REINGEST_VERSION)."""
        if self.config.dedup_enabled and self.document_index_provider and content_hash:
            if not previous_doc_id:  # New document, not version update
                self.document_index_provider.complete_identifier_reservation(
                    doc_id=doc_id,
                    chunk_count=len(chunk_ids),
                    context=context,
                    **self._identifier_kwargs(metadata, ns, content_hash),
                )

    async def _cleanup_failed_ingest(self, error, context, partial_state, content_hash, previous_doc_id) -> None:
        """Undo a failed ingest: ErrorProcessors (e.g. restore the old version
        on a failed REINGEST_VERSION, release quota), release the identifier
        reservation, and delete any vectors already inserted."""
        await self._run_error_processors(error, context, partial_state)

        metadata = partial_state.get("metadata") or {}
        ns = partial_state.get("namespace")
        # Release identifier reservation on failure
        if self.config.dedup_enabled and self.document_index_provider and content_hash:
            if not previous_doc_id:  # Only release if not REINGEST_VERSION
                try:
                    self.document_index_provider.release_identifier(
                        context=context, **self._identifier_kwargs(metadata, ns, content_hash))
                except Exception as cleanup_error:
                    logger.error(f"Failed to release identifier: {cleanup_error}")

        # Attempt vector cleanup if partially inserted
        chunk_ids = partial_state.get("chunk_ids") or []
        if partial_state.get("vectors_inserted") and chunk_ids:
            try:
                await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: self.documents_provider.delete(chunk_ids, ns, context=context)
                )
                logger.info(f"Cleaned up {len(chunk_ids)} orphaned vectors after error")
            except Exception as cleanup_error:
                logger.error(f"Failed to cleanup orphaned vectors: {cleanup_error}")

    async def ingest_text(
        self,
        text: str,
        metadata: dict[str, Any] | None = None,
        chunking_strategy: str = "recursive",
        namespace: str | None = None,
        prepend_metadata: list[str] | None = None,
        context: "RequestContext | None" = None,
        *,
        progress_callback: Optional[Callable[[int], None]] = None
    ) -> dict[str, Any]:
        """
        Ingest text into the knowledge base with deduplication support.

        Args:
            text: Text to ingest
            metadata: Optional metadata
            chunking_strategy: Strategy for chunking (recursive, markdown, etc.)
            namespace: Optional namespace for isolation (multi-user/multi-project)
            prepend_metadata: List of metadata keys to prepend to each chunk text.
                              This embeds the metadata into the vector for better semantic search.
                              Example: ["speaker", "topic"] would prepend "Speaker: X\nTopic: Y\n\n"
            context: Optional request context for middleware (created if not provided)
            progress_callback: Optional keyword-only ``(percent: int) -> None`` hook
                               invoked with a monotonic 0-100 percent of the
                               processing phase at stage boundaries (extraction,
                               chunking, embedding band, storage, indexing). When
                               None (CLI/tests/default) nothing is emitted and
                               there is zero overhead. Any exception it raises is
                               swallowed so a progress hook can never fail ingest.

        Returns:
            Result dictionary with chunks_created count
        """
        import time
        start_time = time.perf_counter()

        _emit = _make_progress_emitter(progress_callback)

        logger.info(f"Ingesting text (length: {len(text)}, strategy: {chunking_strategy}, namespace: {namespace})")

        # Empty-extraction guard: refuse to enrich-and-store emptiness (mirrors the
        # file path). Blank text would otherwise yield a 0-chunk, unsearchable doc
        # that still gets an LLM summary and an `active` status.
        if not text or not text.strip():
            raise EmptyExtractionError("Cannot ingest empty text.")

        # Prepare metadata and namespace (copy: guards and dedup state
        # mutate this dict, which must not leak into the caller's object)
        metadata = dict(metadata) if metadata else {}
        doc_id = str(uuid.uuid4())
        ns = namespace or self.config.default_namespace

        # Create request context if not provided
        if context is None:
            from datetime import datetime, timezone
            from uuid import uuid4
            from stache_ai.middleware.context import RequestContext
            context = RequestContext(
                request_id=str(uuid4()),
                timestamp=datetime.now(timezone.utc),
                namespace=ns,
                source="api"
            )

        # Attach providers to context (guards, enrichers, and error processors need access)
        context.custom["document_index"] = self.document_index_provider
        context.custom["vectordb"] = self.documents_provider
        context.custom["config"] = self.config
        context.custom["namespace_provider"] = self._get_namespace_provider()

        # Steps 1-2: guards and identifier reservation
        skip, previous_doc_id = await self._guard_and_reserve(text, metadata, ns, doc_id, context)
        if skip is not None:
            return skip
        content_hash = metadata.get("content_hash")  # Attached by DeduplicationGuard

        # Step 3: Proceed with ingestion (identifier reserved or REINGEST_VERSION)
        vectors_inserted = False
        chunk_ids = []

        try:
            # Apply enrichment middleware before chunking
            current_text = text
            current_metadata = dict(metadata)  # Copy to avoid mutation
            for enricher in self.enrichers:
                from stache_ai.middleware.chain import MiddlewareRejection
                result = await enricher.process(current_text, current_metadata, context)
                if result.action == "reject":
                    raise MiddlewareRejection(enricher.__class__.__name__, result.reason)
                if result.action == "transform":
                    current_text = result.content or current_text
                    if result.metadata is not None:
                        current_metadata = {**current_metadata, **result.metadata}

            # Use enriched content and metadata
            text = current_text
            metadata = current_metadata
            _emit(10)  # text loaded + enriched

            # Apply suggested namespace if auto-apply was requested
            if "_suggested_namespace_to_apply" in metadata:
                ns = metadata.pop("_suggested_namespace_to_apply")
                logger.info(f"Auto-applying suggested namespace: {ns}")

            # Build metadata prefix first so we can account for its size during chunking
            metadata_prefix = ""
            if prepend_metadata and metadata:
                prefix_lines = []
                for key in prepend_metadata:
                    if key in metadata:
                        # Convert key to title case for readability (e.g., "speaker" -> "Speaker")
                        label = key.replace("_", " ").title()
                        prefix_lines.append(f"{label}: {metadata[key]}")
                if prefix_lines:
                    metadata_prefix = "\n".join(prefix_lines) + "\n\n"
                    logger.info(f"Prepending metadata to chunks: {prepend_metadata}")

            # Calculate effective chunk size accounting for metadata prefix
            prefix_len = len(metadata_prefix)
            if prefix_len > 0:
                # Reduce chunk size to leave room for metadata prefix
                effective_chunk_size = min(
                    self.config.chunk_size,
                    self.config.chunk_max_size - prefix_len
                )
                # Warn if prefix is larger than reserved space
                if prefix_len > self.config.chunk_metadata_reserve:
                    logger.warning(
                        f"Metadata prefix ({prefix_len} chars) exceeds reserved space "
                        f"({self.config.chunk_metadata_reserve} chars). Consider increasing "
                        f"CHUNK_METADATA_RESERVE or reducing metadata."
                    )
            else:
                effective_chunk_size = self.config.chunk_size

            # Use chunking strategy factory with adjusted size
            strategy = ChunkingStrategyFactory.create(chunking_strategy)
            chunk_objects = strategy.chunk(
                text,
                chunk_size=effective_chunk_size,
                chunk_overlap=self.config.chunk_overlap
            )

            # Extract text from chunk objects
            chunks = [chunk.text for chunk in chunk_objects]

            logger.info(f"Created {len(chunks)} chunks (effective size: {effective_chunk_size})")
            _emit(20)  # chunking complete; embedding (the long pole) begins next

            # Prepend metadata to each chunk for embedding
            chunks_for_embedding = [metadata_prefix + chunk for chunk in chunks] if metadata_prefix else chunks

            # Prepare base metadata before embedding (needed for expansion later)
            from datetime import datetime, timezone
            created_at = datetime.now(timezone.utc).isoformat()
            base_metadata = {
                **metadata,
                "doc_id": doc_id,
                "created_at": created_at,
            }
            metadatas = [
                {
                    **base_metadata,
                    "chunk_index": i,
                    "total_chunks": len(chunks),
                }
                for i, _ in enumerate(chunks)
            ]

            # Wrap embedding provider with auto-split if enabled
            split_count = 0
            if self.config.embedding_auto_split_enabled:
                # Choose error classifier based on provider
                provider_name = self.embedding_provider.get_name().lower()
                if 'ollama' in provider_name:
                    error_classifier = OllamaErrorClassifier()
                elif 'bedrock' in provider_name:
                    error_classifier = BedrockErrorClassifier()
                else:
                    error_classifier = None  # Use default

                wrapper = AutoSplitEmbeddingWrapper(
                    provider=self.embedding_provider,
                    max_split_depth=self.config.embedding_auto_split_max_depth,
                    error_classifier=error_classifier,
                    enabled=True
                )

                # Use wrapper for embedding. Interpolate the 20->80 band across
                # embedding batches (the long pole) so the bar visibly climbs.
                results, split_count = wrapper.embed_batch_with_splits(
                    chunks_for_embedding, context=context,
                    progress_callback=lambda done, total: _emit(20 + int(60 * done / total)),
                )

                # Extract embeddings and texts
                embeddings = [r.embedding for r in results]
                texts_to_store = [r.text for r in results]

                # Expand metadata for splits
                expanded_metadatas = []
                for r in results:
                    # Start with metadata from original chunk
                    if r.parent_index is not None and r.parent_index < len(metadatas):
                        meta = {**metadatas[r.parent_index]}
                    else:
                        meta = {**base_metadata, "chunk_index": 0, "total_chunks": len(chunks)}

                    # Add split metadata if this chunk was split
                    if r.was_split:
                        meta['_split'] = True
                        meta['_split_index'] = r.split_index
                        meta['_split_total'] = r.split_total
                        meta['_parent_chunk_index'] = r.parent_index

                    expanded_metadatas.append(meta)

                metadatas = expanded_metadatas
                chunks_for_embedding = texts_to_store
            else:
                # Auto-split disabled, use standard embed_batch (single opaque
                # call -- no per-batch signal, so land at the top of the band).
                embeddings = self.embedding_provider.embed_batch(chunks_for_embedding, context=context)
            _emit(80)  # embedding complete

            # Insert into vector DB (store enriched chunks if metadata was prepended)
            ids = self.documents_provider.insert(
                vectors=embeddings,
                texts=chunks_for_embedding,
                metadatas=metadatas,
                namespace=ns,
                context=context
            )
            vectors_inserted = True
            chunk_ids = ids
            _emit(85)  # vectors stored

            # Create storage result and chunk tuples for middleware
            from stache_ai.middleware.base import StorageResult
            storage_result = StorageResult(
                vector_ids=ids,
                namespace=ns,
                index="documents",
                doc_id=doc_id,
                chunk_count=len(chunks_for_embedding),
                embedding_model=self.embedding_provider.get_name()
            )
            # Prepare chunks as (text, metadata) tuples
            chunk_tuples = list(zip(chunks_for_embedding, metadatas))

            # Call chunk observers after storage (advisory only)
            for observer in self.chunk_observers:
                try:
                    result = await observer.on_chunks_stored(chunk_tuples, storage_result, context)
                    if result.action == "reject":
                        logger.warning(
                            f"Chunk observer {observer.__class__.__name__} rejected storage: {result.reason}. "
                            "This is advisory only - chunks were already stored."
                        )
                except Exception as e:
                    logger.error(f"Chunk observer {observer.__class__.__name__} failed: {e}")

            # Create document summary for catalog/discovery
            # Generate a readable filename if not provided
            if metadata and metadata.get("filename"):
                filename = metadata["filename"]
            else:
                # Create timestamp-based filename with text preview for captures
                from datetime import datetime
                timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
                preview = text[:30].replace("\n", " ").strip()
                if len(text) > 30:
                    preview += "..."
                filename = f"Capture {timestamp} - {preview}"

            # Run post-ingest processors (summary generation, entity extraction, etc.)
            from stache_ai.middleware.chain import MiddlewareChain

            # Populate context with providers for PostIngestProcessors
            context.custom["embedding_provider"] = self.embedding_provider
            context.custom["summaries_provider"] = self.summaries_provider
            context.custom["config"] = self.config
            context.custom["concept_index"] = self.concept_index
            context.custom["vectordb"] = self.vectordb_provider
            context.custom["namespace_provider"] = self._get_namespace_provider()

            artifacts = await MiddlewareChain.run_postingest(
                processors=self.postingest_processors,
                chunks=chunk_tuples,
                storage_result=storage_result,
                context=context
            )

            # Extract summary artifacts (if generated)
            summary_text = artifacts.get("summary")
            headings = artifacts.get("headings", [])
            summary_id = artifacts.get("summary_id")
            _emit(90)  # post-ingest (summary/enrichment) complete

            # Complete identifier reservation (if not REINGEST_VERSION)
            self._complete_reservation(metadata, ns, doc_id, chunk_ids, content_hash, previous_doc_id, context)

            # Create document index entry for efficient metadata queries (dual-write pattern)
            # This is wrapped in try/except to prevent ingestion failure if index write fails
            if self.document_index_provider:
                try:
                    # Text ingestion - file_type is "text", file_size is the text byte size
                    file_size = len(text.encode('utf-8'))

                    # Strip internal metadata flags before storing (prevents leaking to doc metadata)
                    clean_metadata = {
                        k: v for k, v in metadata.items()
                        if not k.startswith("_")
                    }
                    if content_hash:
                        clean_metadata["content_hash"] = content_hash

                    blob_key, blob_content_type = _original_blob_ref(context)
                    text_blob_key = _persist_extracted_text(context, text)
                    # Only pass the retention kwargs that are actually set. A
                    # 0.3.0 third-party DocumentIndexProvider that predates the
                    # retention feature has no **kwargs to absorb them; passing
                    # them unconditionally (all None on a plain ingest) raises
                    # TypeError, swallowed by the except below -> silent index
                    # loss. Omitting them when None calls such a provider with
                    # the exact pre-0.3.1 kwarg set.
                    retention_kwargs = {}
                    if blob_key is not None:
                        retention_kwargs["blob_key"] = blob_key
                    if blob_content_type is not None:
                        retention_kwargs["content_type"] = blob_content_type
                    if text_blob_key is not None:
                        retention_kwargs["text_blob_key"] = text_blob_key
                    self.document_index_provider.create_document(
                        doc_id=doc_id,
                        filename=filename,
                        namespace=ns,
                        chunk_ids=ids,
                        summary=summary_text,
                        summary_embedding_id=summary_id,
                        headings=headings,
                        metadata=clean_metadata,
                        file_type="text",
                        file_size=file_size,
                        chunk_count=len(chunk_ids),
                        source_path=metadata.get("source_path"),
                        content_hash=content_hash,
                        context=context,
                        **retention_kwargs,
                    )
                    logger.info(f"Created document index entry for {filename} (doc_id: {doc_id})")
                except Exception as e:
                    # Log error with full stack trace for debugging
                    logger.error(
                        f"Failed to create document index for {filename}: {e}",
                        exc_info=True,
                        extra={
                            "doc_id": doc_id,
                            "namespace": ns,
                            "metadata_keys": list(metadata.keys()) if metadata else [],
                        }
                    )

            _emit(95)  # document index created; worker sets 100 on DONE
            total_time = time.perf_counter() - start_time
            action = IngestionAction.REINGEST_VERSION if previous_doc_id else IngestionAction.INGEST_NEW

            logger.info(
                "Document ingested successfully",
                extra={
                    "action": action.value,
                    "doc_id": doc_id,
                    "namespace": ns,
                    "chunks_created": len(chunk_ids),
                    "content_hash": content_hash[:16] if content_hash else "none",
                    "previous_doc_id": previous_doc_id,
                    "total_ms": int(total_time * 1000),
                }
            )

            # Build result
            result = {
                "chunks_created": len(chunks),
                "success": True,
                "ids": ids,
                "namespace": ns,
                "doc_id": doc_id,
                "action": action.value,
            }

            # Add split info if any occurred
            if split_count > 0:
                result["splits_created"] = split_count
                result["info"] = [
                    f"{split_count} chunk(s) were auto-split due to embedding token limits"
                ]

            if previous_doc_id:
                result["previous_doc_id"] = previous_doc_id
                result["reason"] = "updated version"
            else:
                result["reason"] = "new document"

            if content_hash:
                result["content_hash"] = content_hash

            return result

        except Exception as e:
            # Recovery: restore old doc on REINGEST_VERSION failure, release
            # quota and the identifier reservation, delete orphaned vectors.
            await self._cleanup_failed_ingest(e, context, {
                "metadata": metadata,
                "doc_id": doc_id,
                "namespace": ns,
                "vectors_inserted": vectors_inserted,
                "chunk_ids": chunk_ids,
            }, content_hash, previous_doc_id)
            raise e

    async def ingest_file(
        self,
        file_path: str,
        metadata: dict[str, Any] | None = None,
        chunking_strategy: str = "auto",
        namespace: str | None = None,
        prepend_metadata: list[str] | None = None,
        context: "RequestContext | None" = None,
        *,
        progress_callback: Optional[Callable[[int], None]] = None
    ) -> dict[str, Any]:
        """
        Ingest a file into the knowledge base with structure-aware processing.

        Uses Docling for hierarchical chunking when appropriate, preserving
        document structure like headings and sections.

        Args:
            file_path: Path to the document file
            metadata: Optional metadata
            chunking_strategy: Strategy for chunking. Use "auto" to select
                              based on file type, or specify explicitly.
            namespace: Optional namespace for isolation
            prepend_metadata: List of metadata keys to prepend to chunks
            context: Optional request context for middleware (created if not provided)
            progress_callback: Optional keyword-only ``(percent: int) -> None`` hook
                               invoked with a monotonic 0-100 percent of the
                               processing phase at stage boundaries (see
                               ``ingest_text``). None (default) emits nothing;
                               a raising callback never fails the ingest.

        Returns:
            Result dictionary with chunks_created count
        """
        _emit = _make_progress_emitter(progress_callback)
        path = Path(file_path)
        # The caller's name for the file (upload routes and the worker pass it in
        # metadata) is the one dedup, the document record and chunks all use;
        # the path may be a temp file ("tmpab12.pdf").
        metadata = dict(metadata) if metadata else {}
        filename = metadata.get("filename") or path.name
        metadata["filename"] = filename
        doc_id = str(uuid.uuid4())
        ns = namespace or self.config.default_namespace

        # Auto-select chunking strategy based on file type
        if chunking_strategy == "auto":
            chunking_strategy = get_chunking_strategy_for_file(path.name)
            logger.info(f"Auto-selected chunking strategy: {chunking_strategy} for {filename}")

        logger.info(f"Ingesting file: {filename} (strategy: {chunking_strategy}, namespace: {namespace})")

        # Create request context if not provided
        if context is None:
            from datetime import datetime, timezone
            from uuid import uuid4
            from stache_ai.middleware.context import RequestContext
            context = RequestContext(
                request_id=str(uuid4()),
                timestamp=datetime.now(timezone.utc),
                namespace=namespace or self.config.default_namespace,
                source="api"
            )

        # Attach providers to context (guards, enrichers, and error processors need access)
        context.custom["document_index"] = self.document_index_provider
        context.custom["vectordb"] = self.documents_provider
        context.custom["config"] = self.config
        context.custom["namespace_provider"] = self._get_namespace_provider()
        # Raw upload size, so a per-file cap can apply to the file and not only
        # to the text extracted from it.
        try:
            context.custom[SOURCE_FILE_BYTES_KEY] = path.stat().st_size
        except OSError:
            pass

        # Load file content for enrichment
        from stache_ai.loaders import load_document
        text = load_document(str(path), path.name)

        # Empty-extraction guard: never enrich-and-store emptiness. A loader that
        # yields no meaningful text (scanned/image-only PDF, corrupt file, or a
        # silent extraction failure — e.g. pdfminer unable to cache CMaps under a
        # read-only serverless filesystem) must fail loudly here, not sail through
        # to produce a healthy-looking `active` doc with a hallucinated summary.
        if not text or not text.strip():
            raise EmptyExtractionError(
                f"No extractable text from '{filename}'; the file may be empty, "
                "scanned/image-only, or an unsupported format. Enable OCR for "
                "scanned PDFs."
            )

        # Steps 1-2: guards (dedup, quota, ...) and identifier reservation,
        # before any AI work so a blocked upload costs nothing.
        skip, previous_doc_id = await self._guard_and_reserve(text, metadata, ns, doc_id, context)
        if skip is not None:
            return skip
        content_hash = metadata.get("content_hash")  # Attached by DeduplicationGuard

        vectors_inserted = False
        chunk_ids: list[str] = []
        try:
            return await self._ingest_file_body(
                path, text, metadata, ns, doc_id, chunking_strategy, prepend_metadata, context,
                _emit, content_hash, previous_doc_id,
                on_inserted=chunk_ids.extend,
            )
        except Exception as e:
            vectors_inserted = bool(chunk_ids)
            await self._cleanup_failed_ingest(e, context, {
                "metadata": metadata,
                "doc_id": doc_id,
                "namespace": ns,
                "vectors_inserted": vectors_inserted,
                "chunk_ids": chunk_ids,
            }, content_hash, previous_doc_id)
            raise

    async def _ingest_file_body(
        self, path, text, metadata, ns, doc_id, chunking_strategy, prepend_metadata, context,
        _emit, content_hash, previous_doc_id, *, on_inserted,
    ) -> dict[str, Any]:
        """ingest_file after the guards: enrich, chunk, embed, store, index."""
        filename = metadata["filename"]

        # Apply enrichment middleware before chunking
        current_text = text
        current_metadata = dict(metadata)
        for enricher in self.enrichers:
            from stache_ai.middleware.chain import MiddlewareRejection
            result = await enricher.process(current_text, current_metadata, context)
            if result.action == "reject":
                raise MiddlewareRejection(enricher.__class__.__name__, result.reason)
            if result.action == "transform":
                current_text = result.content or current_text
                if result.metadata is not None:
                    current_metadata = {**current_metadata, **result.metadata}

        # Use enriched content and metadata
        text = current_text
        metadata = current_metadata
        _emit(10)  # text loaded/extracted + enriched

        # Build metadata prefix
        metadata_prefix = ""
        if prepend_metadata and metadata:
            prefix_lines = []
            for key in prepend_metadata:
                if key in metadata:
                    label = key.replace("_", " ").title()
                    prefix_lines.append(f"{label}: {metadata[key]}")
            if prefix_lines:
                metadata_prefix = "\n".join(prefix_lines) + "\n\n"
                logger.info(f"Prepending metadata to chunks: {prepend_metadata}")

        # Calculate effective chunk size
        prefix_len = len(metadata_prefix)
        if prefix_len > 0:
            effective_chunk_size = min(
                self.config.chunk_size,
                self.config.chunk_max_size - prefix_len
            )
        else:
            effective_chunk_size = self.config.chunk_size

        # Use chunking strategy factory
        strategy = ChunkingStrategyFactory.create(chunking_strategy)

        # For hierarchical chunking, pass file_path (Docling reads structure when
        # available) AND the already-extracted text — the recursive fallback needs it
        # when Docling isn't installed (e.g. serverless), else chunks come out empty.
        if chunking_strategy == "hierarchical":
            chunk_objects = strategy.chunk(
                text,
                chunk_size=effective_chunk_size,
                chunk_overlap=self.config.chunk_overlap,
                file_path=str(path)
            )
        else:
            chunk_objects = strategy.chunk(
                text,
                chunk_size=effective_chunk_size,
                chunk_overlap=self.config.chunk_overlap
            )

        # Extract text and merge chunk-level metadata
        chunks = []
        chunk_metadatas = []
        for chunk in chunk_objects:
            chunks.append(chunk.text)
            # Include any heading metadata from hierarchical chunking
            chunk_metadatas.append(chunk.metadata)

        logger.info(f"Created {len(chunks)} chunks from {filename}")
        _emit(20)  # chunking complete; embedding (the long pole) begins next

        # Prepend metadata to chunks for embedding
        chunks_for_embedding = [metadata_prefix + chunk for chunk in chunks] if metadata_prefix else chunks

        # Prepare base metadata (internal "_" flags stay out of chunk metadata)
        from datetime import datetime, timezone
        chunk_base = {k: v for k, v in metadata.items() if not k.startswith("_")}
        created_at = datetime.now(timezone.utc).isoformat()

        base_metadatas = []
        for i, chunk_meta in enumerate(chunk_metadatas):
            meta = {
                **chunk_base,
                **chunk_meta,  # Include heading info from hierarchical chunking
                "doc_id": doc_id,
                "chunk_index": i,
                "total_chunks": len(chunks),
                "created_at": created_at,
                "filename": filename,
            }
            base_metadatas.append(meta)

        # Generate embeddings with auto-split if enabled
        if self.config.embedding_auto_split_enabled:
            # Choose error classifier based on provider
            provider_name = self.embedding_provider.get_name().lower()
            if 'ollama' in provider_name:
                error_classifier = OllamaErrorClassifier()
            elif 'bedrock' in provider_name:
                error_classifier = BedrockErrorClassifier()
            else:
                error_classifier = None  # Use default

            wrapper = AutoSplitEmbeddingWrapper(
                provider=self.embedding_provider,
                max_split_depth=self.config.embedding_auto_split_max_depth,
                error_classifier=error_classifier,
                enabled=True
            )

            # Use wrapper for embedding. Interpolate the 20->80 band across
            # embedding batches (the long pole) so the bar visibly climbs.
            results, split_count = wrapper.embed_batch_with_splits(
                chunks_for_embedding, context=context,
                progress_callback=lambda done, total: _emit(20 + int(60 * done / total)),
            )

            # Extract embeddings and texts
            embeddings = [r.embedding for r in results]
            texts_to_store = [r.text for r in results]

            # Expand metadata for splits
            metadatas = []
            for r in results:
                # Start with metadata from original chunk
                if r.parent_index is not None and r.parent_index < len(base_metadatas):
                    meta = {**base_metadatas[r.parent_index]}
                else:
                    meta = {
                        **chunk_base,
                        "doc_id": doc_id,
                        "created_at": created_at,
                        "filename": filename,
                    }

                # Add split metadata if this chunk was split
                if r.was_split:
                    meta['_split'] = True
                    meta['_split_index'] = r.split_index
                    meta['_split_total'] = r.split_total
                    meta['_parent_chunk_index'] = r.parent_index

                metadatas.append(meta)

            chunks_for_embedding = texts_to_store
        else:
            # Auto-split disabled, use standard embed_batch (single opaque call
            # -- no per-batch signal, so land at the top of the band).
            embeddings = self.embedding_provider.embed_batch(chunks_for_embedding, context=context)
            metadatas = base_metadatas
            split_count = 0
        _emit(80)  # embedding complete

        # Insert into vector DB
        ids = self.documents_provider.insert(
            vectors=embeddings,
            texts=chunks_for_embedding,
            metadatas=metadatas,
            namespace=ns,
            context=context
        )
        on_inserted(ids)
        _emit(85)  # vectors stored

        # Create storage result and chunk tuples for middleware
        from stache_ai.middleware.base import StorageResult
        storage_result = StorageResult(
            vector_ids=ids,
            namespace=ns,
            index="documents",
            doc_id=doc_id,
            chunk_count=len(chunks_for_embedding),
            embedding_model=self.embedding_provider.get_name()
        )
        # Prepare chunks as (text, metadata) tuples
        chunk_tuples = list(zip(chunks_for_embedding, metadatas))

        # Call chunk observers after storage (advisory only)
        for observer in self.chunk_observers:
            try:
                result = await observer.on_chunks_stored(chunk_tuples, storage_result, context)
                if result.action == "reject":
                    logger.warning(
                        f"Chunk observer {observer.__class__.__name__} rejected storage: {result.reason}. "
                        "This is advisory only - chunks were already stored."
                    )
            except Exception as e:
                logger.error(f"Chunk observer {observer.__class__.__name__} failed: {e}")

        # Run post-ingest processors (summary generation, entity extraction, etc.)
        from stache_ai.middleware.chain import MiddlewareChain

        # Populate context with providers for PostIngestProcessors
        context.custom["embedding_provider"] = self.embedding_provider
        context.custom["summaries_provider"] = self.summaries_provider
        context.custom["config"] = self.config
        context.custom["concept_index"] = self.concept_index
        context.custom["vectordb"] = self.vectordb_provider
        context.custom["namespace_provider"] = self._get_namespace_provider()

        artifacts = await MiddlewareChain.run_postingest(
            processors=self.postingest_processors,
            chunks=chunk_tuples,
            storage_result=storage_result,
            context=context
        )

        # Extract summary artifacts (if generated)
        summary_text = artifacts.get("summary")
        headings = artifacts.get("headings", [])
        summary_id = artifacts.get("summary_id")
        _emit(90)  # post-ingest (summary/enrichment) complete

        # Complete identifier reservation (if not REINGEST_VERSION)
        self._complete_reservation(metadata, ns, doc_id, ids, content_hash, previous_doc_id, context)

        # Create document index entry for efficient metadata queries (dual-write pattern)
        # This is wrapped in try/except to prevent ingestion failure if index write fails
        if self.document_index_provider:
            try:
                # Extract file metadata
                file_extension = path.suffix.lower().lstrip('.')
                file_size = path.stat().st_size if path.exists() else 0
                # Strip internal metadata flags before storing (as ingest_text does)
                clean_metadata = {k: v for k, v in metadata.items() if not k.startswith("_")}
                if content_hash:
                    clean_metadata["content_hash"] = content_hash

                blob_key, blob_content_type = _original_blob_ref(context)
                text_blob_key = _persist_extracted_text(context, text)
                # Only pass the retention kwargs that are actually set, so a
                # 0.3.0 third-party DocumentIndexProvider without **kwargs is
                # called with the exact pre-0.3.1 kwarg set when retention is
                # inactive (see the ingest_text path for the full rationale).
                retention_kwargs = {}
                if blob_key is not None:
                    retention_kwargs["blob_key"] = blob_key
                if blob_content_type is not None:
                    retention_kwargs["content_type"] = blob_content_type
                if text_blob_key is not None:
                    retention_kwargs["text_blob_key"] = text_blob_key
                self.document_index_provider.create_document(
                    doc_id=doc_id,
                    filename=filename,
                    namespace=ns,
                    chunk_ids=ids,
                    summary=summary_text,
                    summary_embedding_id=summary_id,
                    headings=headings,
                    metadata=clean_metadata,
                    file_type=file_extension,
                    file_size=file_size,
                    source_path=metadata.get("source_path"),
                    content_hash=content_hash,
                    context=context,
                    **retention_kwargs,
                )
                logger.info(f"Created document index entry for {filename} (doc_id: {doc_id})")
            except Exception as e:
                # Log error with full stack trace for debugging
                logger.error(
                    f"Failed to create document index for {filename}: {e}",
                    exc_info=True,
                    extra={
                        "doc_id": doc_id,
                        "namespace": ns,
                        "metadata_keys": list(metadata.keys()) if metadata else [],
                    }
                )

        _emit(95)  # document index created; worker sets 100 on DONE

        result = {
            "chunks_created": len(embeddings),
            "success": True,
            "ids": ids,
            "namespace": ns,
            "doc_id": doc_id,
            "chunking_strategy": chunking_strategy,
            "action": (IngestionAction.REINGEST_VERSION if previous_doc_id else IngestionAction.INGEST_NEW).value,
            "reason": "updated version" if previous_doc_id else "new document",
        }
        if previous_doc_id:
            result["previous_doc_id"] = previous_doc_id
        if content_hash:
            result["content_hash"] = content_hash

        # Add split info if any occurred
        if split_count > 0:
            result["splits_created"] = split_count
            result["info"] = [
                f"{split_count} chunk(s) were auto-split due to embedding token limits"
            ]

        return result

    def update_document(
        self,
        doc_id: str,
        namespace: str,
        updates: dict[str, Any],
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """Update document metadata in both DynamoDB and S3 Vectors

        This is a dual-write operation that:
        1. Updates document metadata in DynamoDB document index
        2. Updates metadata for all chunks in S3 Vectors vector store

        CRITICAL: S3 Vectors put_vectors requires BOTH data AND metadata.
        Must fetch vectors with returnData=True before updating.

        Args:
            doc_id: Document UUID
            namespace: Current namespace (for lookup)
            updates: Fields to update (namespace, filename, metadata, headings)

        Returns:
            Dict with:
                - success: bool
                - updated_chunks: int (number of vectors updated)
                - updated_document: bool (document index updated)

        Raises:
            ValueError: If document not found or updates invalid
        """
        if not self.document_index_provider:
            raise ValueError("Document index required for metadata updates")

        # 1. Get chunk IDs from document index
        chunk_ids = self.document_index_provider.get_chunk_ids(doc_id, namespace, context=context)
        if not chunk_ids:
            raise ValueError(f"Document {doc_id} not found in namespace {namespace}")

        new_namespace = updates.get("namespace", namespace)

        # 2. Update S3 Vectors FIRST (idempotent, safe to retry)
        # If this fails, DynamoDB is unchanged and operation can be retried
        chunks_updated = 0

        try:
            # Fetch vectors WITH embeddings using new method
            # Use documents_provider (not vectordb_provider) to match ingestion behavior
            # Don't filter by namespace - we're fetching by exact IDs which are globally unique
            # This handles retry scenarios where vectors may already be in the new namespace
            vectors_data = self.documents_provider.get_vectors_with_embeddings(
                chunk_ids,
                namespace=None,  # Don't filter - IDs are unique
                context=context
            )

            # Prepare metadata updates, filtering out summary chunks
            updated_vectors = []
            updated_metadatas = []
            updated_ids = []

            for vec in vectors_data:
                # Use normalized format from get_vectors_with_embeddings()
                vec_id = vec.get("id")
                embedding = vec.get("vector")
                metadata = vec.get("metadata", {})

                # Skip summary chunks - they're managed separately
                vec_type = metadata.get("_type")
                if vec_type == "document_summary":
                    logger.debug(f"Skipping summary chunk {vec_id}")
                    continue

                # Update namespace in metadata
                if "namespace" in updates:
                    metadata["namespace"] = new_namespace

                # Update filename in metadata
                if "filename" in updates:
                    metadata["filename"] = updates["filename"]

                # Merge custom metadata
                if "metadata" in updates:
                    # Preserve system metadata (_type, doc_id, chunk_index, etc)
                    system_keys = {k for k in metadata.keys() if k.startswith("_")}
                    system_metadata = {k: metadata[k] for k in system_keys}

                    # Merge user metadata
                    metadata.update(updates["metadata"])
                    metadata.update(system_metadata)  # System metadata takes precedence

                updated_ids.append(vec_id)
                updated_metadatas.append(metadata)
                updated_vectors.append(embedding)

            if not updated_ids:
                logger.warning(f"No regular chunks found for document {doc_id} (only summaries?)")
            else:
                # Re-write vectors with updated metadata
                # Provider insert() is an upsert - updates metadata in-place
                # Use documents_provider to match ingestion behavior
                batch_size = self.documents_provider.max_batch_size
                for i in range(0, len(updated_ids), batch_size):
                    batch_ids = updated_ids[i:i + batch_size]
                    batch_vectors = updated_vectors[i:i + batch_size]
                    batch_metadatas = updated_metadatas[i:i + batch_size]

                    # Extract text from metadata (already normalized)
                    # Remove 'text' from metadata dicts to avoid metadata size issues
                    texts = []
                    cleaned_metadatas = []
                    for j, m in enumerate(batch_metadatas):
                        text = m.get("text", "")
                        if not text:
                            logger.warning(f"Chunk {batch_ids[j]} has empty text field during update")
                        texts.append(text)

                        # Remove text from metadata dict (will be passed separately)
                        cleaned_meta = {k: v for k, v in m.items() if k != "text"}
                        cleaned_metadatas.append(cleaned_meta)

                    self.documents_provider.insert(
                        ids=batch_ids,
                        vectors=batch_vectors,
                        texts=texts,
                        metadatas=cleaned_metadatas,
                        namespace=new_namespace,  # Namespace in metadata updated
                        context=context
                    )

                chunks_updated = len(updated_ids)
                logger.info(f"Updated {chunks_updated} chunk vectors for document {doc_id}")

        except Exception as e:
            logger.error(f"Failed to update vectors for document {doc_id}: {e}")
            # Raise exception - vectors must be updated before DynamoDB
            # Caller can retry since DynamoDB is unchanged
            raise RuntimeError(f"Vector update failed: {e}") from e

        # 3. Update DynamoDB document index SECOND (after vectors succeed)
        # If DynamoDB update fails, vectors have updated metadata but are still searchable
        # User can retry the operation to fix DynamoDB consistency
        doc_updated = False
        try:
            doc_updated = self.document_index_provider.update_document_metadata(
                doc_id, namespace, updates, context=context
            )
        except Exception as e:
            logger.error(f"Failed to update document index for {doc_id}: {e}")
            # Log warning but don't raise - vectors are already updated
            # Admin can manually fix DynamoDB inconsistency
            logger.warning(
                f"INCONSISTENCY: Vectors updated for {doc_id} but document index failed. "
                f"Remediation steps:\n"
                f"1. Retry the update operation (vectors are idempotent)\n"
                f"2. Or manually fix DynamoDB: update_document_metadata('{doc_id}', '{namespace}', {updates})\n"
                f"Error: {e}"
            )

        return {
            "success": doc_updated,
            "updated_chunks": chunks_updated,
            "updated_document": doc_updated,
            "doc_id": doc_id,
            "namespace": new_namespace
        }

    def get_available_chunking_strategies(self) -> list[str]:
        """Get list of available chunking strategies"""
        return ChunkingStrategyFactory.get_available_strategies()

    # ==================== Context-aware document operations ====================
    # Thin delegations used by API routes (and other frontends) so every data
    # access flows through the pipeline with a RequestContext. Providers may
    # scope behavior on the context; core providers ignore it.

    def list_documents(
        self,
        namespace: str | None = None,
        limit: int = 100,
        last_evaluated_key: dict[str, Any] | None = None,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """List documents via the document index provider (paginated)."""
        return self.document_index_provider.list_documents(
            namespace=namespace,
            limit=limit,
            last_evaluated_key=last_evaluated_key,
            context=context,
        )

    def get_document_record(
        self,
        doc_id: str,
        namespace: str | None = None,
        context: "RequestContext | None" = None
    ) -> dict[str, Any] | None:
        """Get a document's metadata record from the document index."""
        return self.document_index_provider.get_document(doc_id, namespace, context=context)

    def get_document_chunks(
        self,
        ids: list[str],
        context: "RequestContext | None" = None
    ) -> list[dict[str, Any]]:
        """Retrieve chunk records by vector IDs."""
        return self.vectordb_provider.get_by_ids(ids=ids, context=context)

    def discover_documents(
        self,
        query: str,
        top_k: int = 10,
        namespace: str | None = None,
        context: "RequestContext | None" = None
    ) -> list[dict[str, Any]]:
        """Semantic discovery over document summaries (embed query + search)."""
        query_embedding = self.embedding_provider.embed(query, context=context)
        return self.summaries_provider.search_summaries(
            query_vector=query_embedding,
            top_k=top_k,
            namespace=namespace,
            context=context,
        )

    def soft_delete_document(
        self,
        doc_id: str,
        namespace: str,
        deleted_by: str | None = "api",
        delete_reason: str = "user_initiated",
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """Soft delete a document (move to trash) and mark its vectors."""
        result = self.document_index_provider.soft_delete_document(
            doc_id=doc_id,
            namespace=namespace,
            deleted_by=deleted_by,
            delete_reason=delete_reason,
            context=context,
        )

        # Update vector status to exclude from search results
        chunk_ids = result.get("chunk_ids", [])
        if chunk_ids and hasattr(self.vectordb_provider, "update_status"):
            try:
                self.vectordb_provider.update_status(chunk_ids, namespace, "deleting", context=context)
                logger.info(f"Updated {len(chunk_ids)} vectors to deleting status")
            except Exception as e:
                # Log but don't fail - document is already in trash
                logger.warning(f"Failed to update vector status: {e}")

        return result

    async def _hard_delete_document(
        self,
        doc_id: str,
        namespace: str,
        chunk_ids: list[str],
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """Shared hard-delete sequence: vectors, index entry, delete observers.

        The single implementation of permanent deletion — every route/frontend
        path funnels here so behavior (and observer notification) never diverges.
        """
        # Delete from vector database first (atomic operation pattern)
        self.vectordb_provider.delete(chunk_ids, namespace=namespace, context=context)

        # Delete from document index
        self.document_index_provider.delete_document(doc_id, namespace, context=context)

        # Fire delete observers now that the doc is permanently gone
        # (e.g. concept-link cleanup). No-op without enterprise plugins.
        await self.notify_document_deleted(doc_id, namespace, context=context)

        logger.info(f"Permanently deleted document {doc_id} ({len(chunk_ids)} chunks) from {namespace}")

        return {
            "doc_id": doc_id,
            "namespace": namespace,
            "chunks_deleted": len(chunk_ids),
        }

    async def permanently_delete_document(
        self,
        doc_id: str,
        namespace: str,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """Permanently delete a document by ID (vectors + index + observers).

        Raises:
            ValueError: If the document has no chunks / does not exist.
        """
        chunk_ids = self.document_index_provider.get_chunk_ids(doc_id, namespace, context=context)
        if not chunk_ids:
            raise ValueError(f"Document not found: {doc_id}")
        return await self._hard_delete_document(doc_id, namespace, chunk_ids, context=context)

    async def delete_documents_by_filename(
        self,
        filename: str,
        namespace: str,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """Permanently delete a document looked up by filename in a namespace.

        Uses the document index when available (preferred), falling back to a
        metadata-match delete on the documents provider.

        Raises:
            ValueError: If the document is not found or has no chunks.
            NotImplementedError: If the fallback provider lacks delete_by_metadata.
        """
        if self.document_index_provider:
            # Direct GSI2 lookup by filename in the namespace
            target_doc = self.document_index_provider.get_document_by_source_path(
                namespace=namespace,
                filename=filename,
                context=context,
            )

            if not target_doc:
                raise ValueError(f"Document not found: {filename}")

            doc_id = target_doc.get('doc_id')
            chunk_ids = target_doc.get('chunk_ids', [])

            if not chunk_ids:
                raise ValueError(f"Document has no chunks: {filename}")

            result = await self._hard_delete_document(doc_id, namespace, chunk_ids, context=context)
            logger.info(f"Deleted document {filename} ({len(chunk_ids)} chunks) from {namespace}")
            return result

        # Fallback: delete chunks by metadata match (backwards compatibility)
        result = self.documents_provider.delete_by_metadata(
            field="filename",
            value=filename,
            namespace=namespace,
            context=context,
        )
        logger.info(f"Deleted {result['deleted']} chunks for filename: {filename}")
        return {"chunks_deleted": result["deleted"]}

    def list_trash(
        self,
        namespace: str | None = None,
        limit: int = 50,
        next_key: str | None = None,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """List documents in trash (30-day retention)."""
        return self.document_index_provider.list_trash(
            namespace=namespace,
            limit=limit,
            next_key=next_key,
            context=context,
        )

    def restore_document(
        self,
        doc_id: str,
        namespace: str,
        deleted_at_ms: int,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """Restore a document from trash and reactivate its vectors."""
        result = self.document_index_provider.restore_document(
            doc_id=doc_id,
            namespace=namespace,
            deleted_at_ms=deleted_at_ms,
            context=context,
        )

        # Restore vector status to active
        chunk_ids = result.get("chunk_ids", [])
        if chunk_ids and hasattr(self.vectordb_provider, "update_status"):
            try:
                self.vectordb_provider.update_status(chunk_ids, namespace, "active", context=context)
            except Exception as e:
                # Log but don't fail - document is already restored
                logger.warning(f"Failed to restore vector status: {e}")

        return result

    def purge_trash_entry(
        self,
        doc_id: str,
        namespace: str,
        deleted_at_ms: int,
        deleted_by: str | None = "api",
        filename: str | None = None,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """Permanently delete a trash entry (creates an async cleanup job).

        Observer notification happens when the cleanup worker completes the
        purge, not here.
        """
        return self.document_index_provider.permanently_delete_document(
            doc_id=doc_id,
            namespace=namespace,
            deleted_at_ms=deleted_at_ms,
            deleted_by=deleted_by,
            filename=filename,  # Use trash entry filename for correct PK
            context=context,
        )

    def regenerate_document_summary(
        self,
        summary_text: str,
        metadata: dict[str, Any],
        namespace: str,
        summary_id: str | None = None,
        context: "RequestContext | None" = None
    ) -> str:
        """Embed and store a document summary record (summary migration)."""
        summary_embedding = self.embedding_provider.embed(summary_text, context=context)
        sid = summary_id or str(uuid.uuid4())
        self.vectordb_provider.insert(
            vectors=[summary_embedding],
            texts=[summary_text],
            metadatas=[metadata],
            ids=[sid],
            namespace=namespace,
            context=context,
        )
        return sid

    async def query(
        self,
        question: str,
        top_k: int = 5,
        synthesize: bool = True,
        namespace: str | None = None,
        rerank: bool = False,
        model: str | None = None,
        filter: dict[str, Any] | None = None,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """
        Query the knowledge base

        Args:
            question: User question
            top_k: Number of results to retrieve
            synthesize: Whether to use LLM synthesis
            namespace: Optional namespace to search within
            rerank: Whether to rerank results for better relevance
            model: Optional model ID to use for synthesis (overrides default)
            filter: Optional metadata filter (e.g., {"source": "meeting notes"})
            context: Optional request context for middleware (created if not provided)

        Returns:
            Dictionary with question, answer (if synthesize=True), and sources
        """
        logger.info(f"Querying: {question} (synthesize={synthesize}, namespace={namespace}, rerank={rerank}, model={model}, filter={filter})")

        # Use provided namespace or default from config
        ns = namespace or self.config.default_namespace

        # Create request context if not provided
        if context is None:
            from datetime import datetime, timezone
            from uuid import uuid4
            from stache_ai.middleware.context import RequestContext
            context = RequestContext(
                request_id=str(uuid4()),
                timestamp=datetime.now(timezone.utc),
                namespace=ns,
                source="api"
            )

        # Create query context for middleware
        from stache_ai.middleware.context import QueryContext
        query_context = QueryContext.from_request_context(
            context=context,
            query=question,
            top_k=top_k,
            filters=filter
        )

        # Apply query processor middleware
        current_query = question
        current_filters = filter
        for processor in self.query_processors:
            from stache_ai.middleware.chain import MiddlewareRejection
            result = await processor.process(current_query, current_filters, query_context)
            if result.action == "reject":
                raise MiddlewareRejection(processor.__class__.__name__, result.reason)
            if result.action == "transform":
                current_query = result.query or current_query
                current_filters = result.filters or current_filters

        # Use processed query and filters
        question = current_query
        filter = current_filters

        # Generate query embedding (uses embed_query for providers that differentiate)
        query_embedding = self.embedding_provider.embed_query(question, context=context)

        # Sanitize filter: remove reserved keys that conflict with explicit parameters
        sanitized_filter = None
        if filter:
            reserved_keys = {'namespace', '_type'}  # namespace handled separately, _type is internal
            sanitized_filter = {k: v for k, v in filter.items() if k not in reserved_keys}
            removed = set(filter.keys()) - set(sanitized_filter.keys())
            if removed:
                logger.warning(f"Removed reserved keys from filter: {removed}")
            if not sanitized_filter:
                sanitized_filter = None

        # Note: Deleted documents are excluded by vector-level status filter in VectorDBProvider
        # The provider's search() method filters out vectors with status != "active"

        # Search vector DB - fetch more results if reranking
        search_top_k = top_k * 3 if rerank else top_k
        results = self.documents_provider.search(
            query_vector=query_embedding,
            top_k=search_top_k,
            namespace=ns,
            filter=sanitized_filter,
            context=context
        )

        # Format sources - include namespace in metadata for downstream consumers
        sources = [
            {
                "text": result["text"],
                "content": result["text"],  # Alias for LLM providers expecting 'content'
                "metadata": {**result["metadata"], "namespace": result.get("namespace", "default")},
                "score": result.get("score", 0)
            }
            for result in results
        ]

        # Convert to SearchResult objects for result processors
        from stache_ai.middleware.results import SearchResult
        search_results = [
            SearchResult(
                text=s["text"],
                score=s["score"],
                metadata=s["metadata"],
                vector_id=s.get("id", "")
            )
            for s in sources
        ]

        # Apply result processor middleware
        for processor in self.result_processors:
            from stache_ai.middleware.chain import MiddlewareRejection
            result = await processor.process(search_results, query_context)
            if result.action == "reject":
                raise MiddlewareRejection(processor.__class__.__name__, result.reason)
            if result.action == "allow" and result.results is not None:
                search_results = result.results

        # Convert back to dict format for response
        sources = [
            {
                "text": r.text,
                "content": r.text,
                "metadata": r.metadata,
                "score": r.score
            }
            for r in search_results
        ]

        # Apply reranking if requested
        if rerank and sources and self.reranker_provider:
            logger.info(f"Reranking {len(sources)} results")
            sources = self.reranker_provider.rerank(question, sources, top_k=top_k, context=context)
        elif rerank and not self.reranker_provider:
            logger.warning("Reranking requested but no reranker configured")
            sources = sources[:top_k]
        else:
            sources = sources[:top_k]

        response = {
            "question": question,
            "sources": sources,
            "namespace": ns,
            "reranked": rerank and self.reranker_provider is not None
        }

        # Optionally synthesize answer
        if synthesize and sources:
            # Use custom model if specified, otherwise use default provider
            if model:
                answer = self.llm_provider.generate_with_context_and_model(
                    query=question,
                    context=sources,
                    model_id=model,
                    request_context=context
                )
                response["model"] = model
            else:
                answer = self.llm_provider.generate_with_context(
                    query=question,
                    context=sources,
                    request_context=context
                )
            response["answer"] = answer

        return response

    def search(
        self,
        query: str,
        top_k: int = 5,
        namespace: str | None = None
    ) -> dict[str, Any]:
        """
        Search without LLM synthesis (faster)

        Args:
            query: Search query
            top_k: Number of results
            namespace: Optional namespace to search within

        Returns:
            Search results
        """
        return self.query(query, top_k=top_k, synthesize=False, namespace=namespace)

    async def create_insight(
        self,
        content: str,
        namespace: str,
        tags: list[str] | None = None,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """
        Create a new insight (user note with semantic search capability)

        Args:
            content: The insight content text
            namespace: Namespace for organizing insights
            tags: Optional tags for categorization

        Returns:
            Dictionary with insight_id and other metadata
        """
        logger.info(f"Creating insight in namespace: {namespace}")

        # Generate insight ID
        insight_id = str(uuid.uuid4())

        # Create request context if not provided (guards need a context)
        if context is None:
            from datetime import datetime as _dt, timezone as _tz
            from uuid import uuid4
            from stache_ai.middleware.context import RequestContext
            context = RequestContext(
                request_id=str(uuid4()),
                timestamp=_dt.now(_tz.utc),
                namespace=namespace,
                source="api"
            )

        # Build metadata
        from datetime import datetime, timezone
        created_at = datetime.now(timezone.utc).isoformat()
        metadata = {
            "namespace": namespace,
            "created_at": created_at,
            "_type": "insight"
        }

        # Only include tags if provided and not empty
        if tags:
            metadata["tags"] = tags

        # Honor the ingest-guard seam: creating an insight stores a vector, like
        # ingest, so it must run the same guards (rate/resource limits, ACL, any
        # deployment guard). A raised LimitExceededError/ForbiddenError
        # propagates to the route's existing handlers.
        context.custom["document_index"] = self.document_index_provider
        context.custom["vectordb"] = self.insights_provider
        context.custom["config"] = self.config
        context.custom["namespace_provider"] = self._get_namespace_provider()
        await self._apply_ingest_guards(content, metadata, context)

        # Generate embedding for the insight content
        embedding = self.embedding_provider.embed(content, context=context)

        # Insert into insights provider
        ids = self.insights_provider.insert(
            vectors=[embedding],
            texts=[content],
            metadatas=[metadata],
            ids=[insight_id],
            namespace=namespace,
            context=context
        )

        logger.info(f"Created insight {insight_id} in namespace {namespace}")

        return {
            "insight_id": insight_id,
            "success": True,
            "namespace": namespace,
            "created_at": created_at,
            "tags": tags
        }

    async def search_insights(
        self,
        query: str,
        namespace: str,
        top_k: int = 10,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """
        Search insights using semantic search

        Args:
            query: Search query text
            namespace: Namespace to search within
            top_k: Maximum number of results to return

        Returns:
            Dictionary with search results
        """
        logger.info(f"Searching insights in namespace: {namespace} with query: {query}")

        # Create request context if not provided (query processors need one)
        if context is None:
            from datetime import datetime, timezone
            from uuid import uuid4
            from stache_ai.middleware.context import RequestContext
            context = RequestContext(
                request_id=str(uuid4()),
                timestamp=datetime.now(timezone.utc),
                namespace=namespace,
                source="api"
            )

        # Honor the query-processor seam: searching insights is a query, like
        # query(), so it must run the same processors (rate limits, ACL filter
        # injection, any deployment processor). A raised
        # LimitExceededError/ForbiddenError propagates to the route's handlers.
        from stache_ai.middleware.context import QueryContext
        query_context = QueryContext.from_request_context(
            context=context,
            query=query,
            top_k=top_k,
            filters={"_type": "insight"},
        )

        current_query = query
        current_filters = {"_type": "insight"}
        for processor in self.query_processors:
            from stache_ai.middleware.chain import MiddlewareRejection
            result = await processor.process(current_query, current_filters, query_context)
            if result.action == "reject":
                raise MiddlewareRejection(processor.__class__.__name__, result.reason)
            if result.action == "transform":
                current_query = result.query or current_query
                if result.filters is not None:
                    # Keep the insight scope regardless of processor filters so a
                    # processor cannot widen the search beyond insights.
                    current_filters = {**result.filters, "_type": "insight"}
        query = current_query

        # Generate embedding for the query
        query_embedding = self.embedding_provider.embed(query, context=context)

        # Search insights provider
        results = self.insights_provider.search(
            query_vector=query_embedding,
            top_k=top_k,
            namespace=namespace,
            filter=current_filters,
            context=context
        )

        logger.info(f"Found {len(results)} insights matching query")

        return {"insights": results, "count": len(results)}

    def delete_insight(
        self,
        insight_id: str,
        namespace: str,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """
        Delete an insight by ID

        Args:
            insight_id: The insight ID to delete
            namespace: Namespace containing the insight

        Returns:
            Dictionary with deletion status
        """
        logger.info(f"Deleting insight {insight_id} from namespace {namespace}")

        # Delete from insights provider by ID
        result = self.insights_provider.delete(
            ids=[insight_id],
            namespace=namespace,
            context=context
        )

        logger.info(f"Deleted insight {insight_id}")

        return {
            "success": True,
            "insight_id": insight_id,
            "namespace": namespace
        }

    def get_providers_info(self) -> dict[str, str]:
        """Get information about current providers"""
        info = {
            "embedding_provider": self.embedding_provider.get_name(),
            "llm_provider": self.llm_provider.get_name(),
            "vectordb_provider": self.vectordb_provider.get_name(),
            "embedding_dimensions": self.embedding_provider.get_dimensions(),
        }

        # Add separate index providers if using s3vectors
        if self.config.vectordb_provider == "s3vectors":
            info["documents_provider"] = self.documents_provider.get_name()
            info["summaries_provider"] = self.summaries_provider.get_name()
            info["insights_provider"] = self.insights_provider.get_name()

        return info

    async def delete_document(
        self,
        doc_id: str,
        namespace: str,
        context: "RequestContext | None" = None
    ) -> dict[str, Any]:
        """
        Delete a document by ID

        Args:
            doc_id: The document ID to delete
            namespace: Namespace containing the document
            context: Optional request context for middleware (created if not provided)

        Returns:
            Dictionary with deletion status
        """
        logger.info(f"Deleting document {doc_id} from namespace {namespace}")

        # Create request context if not provided
        if context is None:
            from datetime import datetime, timezone
            from uuid import uuid4
            from stache_ai.middleware.context import RequestContext
            context = RequestContext(
                request_id=str(uuid4()),
                timestamp=datetime.now(timezone.utc),
                namespace=namespace,
                source="api"
            )

        # Create delete target
        from stache_ai.middleware.base import DeleteTarget
        target = DeleteTarget(
            target_type="document",
            doc_id=doc_id,
            namespace=namespace
        )

        # Populate context with providers for DeleteObservers
        context.custom["config"] = self.config
        context.custom["concept_index"] = self.concept_index

        # Call delete observers (pre-delete)
        for observer in self.delete_observers:
            from stache_ai.middleware.chain import MiddlewareRejection
            result = await observer.on_delete(target, context)
            if result.action == "reject":
                raise MiddlewareRejection(observer.__class__.__name__, result.reason)

        # Delete from document index (if enabled)
        if self.document_index_provider:
            try:
                self.document_index_provider.delete_document(doc_id, namespace, context=context)
                logger.info(f"Deleted document index entry for {doc_id}")
            except Exception as e:
                logger.error(f"Failed to delete document index for {doc_id}: {e}")

        # Delete chunks from vector DB
        # Query for all chunks belonging to this document
        filter_dict = {"doc_id": doc_id}

        # For providers that support metadata filtering, delete by filter
        # Otherwise, we'd need to query first to get IDs (not implemented here)
        try:
            # Delete chunks with this doc_id
            self.documents_provider.delete(
                namespace=namespace,
                filter=filter_dict,
                context=context
            )
            logger.info(f"Deleted document chunks for {doc_id}")
        except Exception as e:
            logger.error(f"Failed to delete document chunks for {doc_id}: {e}")
            raise

        # Delete summary if exists
        try:
            # Query for summary with this doc_id
            summary_filter = {"_type": "document_summary", "doc_id": doc_id}
            self.summaries_provider.delete(
                namespace=namespace,
                filter=summary_filter,
                context=context
            )
            logger.info(f"Deleted document summary for {doc_id}")
        except Exception as e:
            # Non-critical - log and continue
            logger.warning(f"Failed to delete document summary for {doc_id}: {e}")

        # Call delete observers (post-delete)
        for observer in self.delete_observers:
            try:
                await observer.on_delete_complete(target, context)
            except Exception as e:
                logger.error(f"Delete observer {observer.__class__.__name__} on_delete_complete failed: {e}")

        return {
            "success": True,
            "doc_id": doc_id,
            "namespace": namespace
        }

    async def notify_document_deleted(
        self,
        doc_id: str,
        namespace: str,
        context: "RequestContext | None" = None
    ) -> None:
        """Run delete observers for a document that has ALREADY been permanently
        removed (permanent-delete route, trash purge).

        Unlike delete_document(), this does not touch vectors or the index — it
        only fires observer-side cleanup (e.g. concept-link removal). It is a
        no-op when no delete observers are installed, so it costs nothing on
        deployments without enterprise plugins. Errors never propagate: the
        document is already gone and cleanup is best-effort.

        Do NOT call this on soft-delete (trash) — observers permanently drop
        derived data (concept links) that a restore cannot rebuild.
        """
        observers = self.delete_observers
        if not observers:
            return

        if context is None:
            from datetime import datetime, timezone
            from uuid import uuid4
            from stache_ai.middleware.context import RequestContext
            context = RequestContext(
                request_id=str(uuid4()),
                timestamp=datetime.now(timezone.utc),
                namespace=namespace,
                source="api"
            )

        from stache_ai.middleware.base import DeleteTarget
        target = DeleteTarget(
            target_type="document",
            doc_id=doc_id,
            namespace=namespace
        )
        context.custom["config"] = self.config
        context.custom["concept_index"] = self.concept_index

        for observer in observers:
            try:
                await observer.on_delete(target, context)
            except Exception as e:
                logger.error(f"Delete observer {observer.__class__.__name__} on_delete failed: {e}")
        for observer in observers:
            try:
                await observer.on_delete_complete(target, context)
            except Exception as e:
                logger.error(f"Delete observer {observer.__class__.__name__} on_delete_complete failed: {e}")


# Global pipeline instance with thread-safe initialization
_pipeline: RAGPipeline | None = None
_pipeline_lock = threading.Lock()


def get_pipeline() -> RAGPipeline:
    """Get or create global pipeline instance (thread-safe)"""
    global _pipeline
    if _pipeline is None:
        with _pipeline_lock:
            # Double-check pattern
            if _pipeline is None:
                _pipeline = RAGPipeline()
    return _pipeline
