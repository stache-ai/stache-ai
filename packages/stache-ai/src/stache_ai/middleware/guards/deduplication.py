"""Deduplication guard for hash-based duplicate detection."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, TYPE_CHECKING

from stache_ai.middleware.base import IngestGuard, GuardResult
from stache_ai.utils.hashing import compute_hash_async

if TYPE_CHECKING:
    from stache_ai.middleware.context import RequestContext

logger = logging.getLogger(__name__)


class DeduplicationGuard(IngestGuard):
    """Guard that blocks duplicate content ingestion.

    Handles REINGEST_VERSION case: if content hash differs at same path,
    triggers soft delete of old version before allowing new ingestion.

    Priority: 50 (runs early, before expensive operations)
    """

    priority = 50
    on_error = "allow"  # Don't block on dedup failure

    async def validate(
        self,
        content: str,
        metadata: dict[str, Any],
        context: "RequestContext"
    ) -> GuardResult:
        """Check for duplicate content via hash lookup."""
        import time

        document_index = context.custom.get("document_index")
        vectordb = context.custom.get("vectordb")  # NEW: for soft delete
        config = context.custom.get("config")

        if not config or not config.dedup_enabled:
            return GuardResult(action="allow")

        if not document_index:
            logger.warning("Dedup enabled but document_index not available")
            return GuardResult(action="allow")

        start_time = time.perf_counter()

        # Step 1: Compute content hash
        content_hash = await compute_hash_async(content)
        hash_time = time.perf_counter() - start_time

        # Step 2: Check for existing document using GSI2 (source_path or filename)
        source_path = metadata.get("source_path")
        filename = metadata.get("filename")

        # Dedup needs a real identifier. Content that carries neither a
        # source_path nor an explicit filename (an insight, a bare text
        # capture) would otherwise fall back to a shared default and collide
        # with every other identifier-less item in the namespace -- and the
        # REINGEST_VERSION branch below would then SOFT-DELETE an unrelated
        # document. Skip dedup entirely rather than key off a default.
        if not source_path and not filename:
            return GuardResult(action="allow")

        existing = document_index.get_document_by_source_path(
            namespace=context.namespace,
            source_path=source_path,
            filename=filename,
            context=context,
        )

        lookup_time = time.perf_counter() - start_time - hash_time

        if existing:
            # Hash match at same identifier → SKIP
            if existing.get("content_hash") == content_hash:
                logger.info(
                    "Duplicate content detected - blocking ingestion",
                    extra={
                        "guard": "DeduplicationGuard",
                        "action": "reject",
                        "content_hash": content_hash[:16],
                        "namespace": context.namespace,
                        "existing_doc_id": existing["doc_id"],
                        "hash_compute_ms": int(hash_time * 1000),
                        "lookup_ms": int(lookup_time * 1000),
                    }
                )

                return GuardResult(
                    action="reject",
                    reason=f"duplicate content (hash: {content_hash[:16]}...)",
                    metadata={
                        "existing_doc_id": existing["doc_id"],
                        "content_hash": content_hash,
                    }
                )

            # Different hash at the same identifier → REINGEST_VERSION, but only
            # when the caller named a source_path (the CLI's stable identity).
            # A filename alone is not an identity: the web app and Android send
            # just the base name, so "a/README.md" and "b/README.md" in one
            # namespace are different documents and the second must not move
            # the first to trash. Ingest it as a new document.
            if not source_path:
                return GuardResult(action="allow", metadata={"content_hash": content_hash})

            logger.info(
                "Content updated at same path - triggering REINGEST_VERSION",
                extra={
                    "guard": "DeduplicationGuard",
                    "action": "allow_reingest",
                    "old_hash": (existing.get("content_hash") or "")[:16],
                    "new_hash": content_hash[:16],
                    "namespace": context.namespace,
                    "previous_doc_id": existing["doc_id"],
                }
            )

            # Soft delete old version (best-effort)
            deleted_at_ms = None
            if document_index and vectordb:
                try:
                    # Soft delete old document
                    old_doc = document_index.soft_delete_document(
                        doc_id=existing["doc_id"],
                        namespace=context.namespace,
                        delete_reason="reingest_version",
                        context=context,
                    )
                    deleted_at_ms = old_doc.get("deleted_at_ms")

                    # Update vector status to deleting (best-effort)
                    if old_doc.get("chunk_ids"):
                        # update_status is synchronous; run off the event loop
                        await asyncio.to_thread(
                            vectordb.update_status,
                            ids=old_doc["chunk_ids"],
                            namespace=context.namespace,
                            status="deleting",
                            context=context,
                        )

                    logger.info(
                        "Old version soft-deleted for REINGEST_VERSION",
                        extra={
                            "previous_doc_id": existing["doc_id"],
                            "chunks_marked_deleting": len(old_doc.get("chunk_ids", [])),
                            "deleted_at_ms": deleted_at_ms,
                        }
                    )
                except Exception as e:
                    # Log error but don't block ingestion
                    logger.error(
                        f"Failed to soft delete old version: {e}",
                        extra={"previous_doc_id": existing["doc_id"]}
                    )

            # Allow new version to ingest
            return GuardResult(
                action="allow",
                metadata={
                    "content_hash": content_hash,
                    "_reingest_version": True,
                    "_previous_doc_id": existing["doc_id"],
                    "_deleted_at_ms": deleted_at_ms,  # Needed for error recovery
                }
            )

        # No duplicate - allow ingestion and attach hash
        return GuardResult(
            action="allow",
            metadata={"content_hash": content_hash}
        )
