"""ingest_file runs the same ingest lifecycle as ingest_text.

Before 0.3.6 file uploads (the web app, /api/upload, the async worker) went
through ingest_file, which never ran the ingest guards: no dedup, no quota
reservation, no cleanup on failure. These tests drive the real
DeduplicationGuard and ReingestRecoveryProcessor against an in-memory
document index.
"""
from __future__ import annotations

import itertools
from unittest.mock import MagicMock

import pytest

from stache_ai.middleware.base import GuardResult
from stache_ai.middleware.error_processors.reingest_recovery import ReingestRecoveryProcessor
from stache_ai.middleware.guards.deduplication import DeduplicationGuard
from stache_ai.rag.pipeline import SOURCE_FILE_BYTES_KEY, RAGPipeline

pytestmark = pytest.mark.anyio


class MemoryIndex:
    """Just enough of a DocumentIndexProvider for the dedup lifecycle."""

    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.reservations: dict[str, dict] = {}
        self._ms = itertools.count(1_000)

    @staticmethod
    def _ident(content_hash, filename, namespace, source_path):
        if source_path and not source_path.startswith("/tmp"):
            return f"SOURCE#{namespace}#{source_path}"
        return f"HASH#{namespace}#{content_hash}#{filename}"

    # dedup lookups
    def get_document_by_source_path(self, namespace, source_path=None, filename=None, context=None):
        for d in self.docs.values():
            if d["namespace"] != namespace or d["status"] != "active":
                continue
            if (source_path and d.get("source_path") == source_path) or (
                    not source_path and d["filename"] == filename):
                return dict(d)
        return None

    def reserve_identifier(self, content_hash, filename, namespace, doc_id, source_path=None,
                           file_size=None, file_modified_at=None, metadata=None, context=None):
        key = self._ident(content_hash, filename, namespace, source_path)
        if key in self.reservations:
            return False
        self.reservations[key] = {"doc_id": doc_id, "namespace": namespace, "status": "pending"}
        return True

    def get_document_by_identifier(self, content_hash, filename, namespace, source_path=None, context=None):
        r = self.reservations.get(self._ident(content_hash, filename, namespace, source_path))
        return dict(r) if r and r["status"] == "complete" else None

    def complete_identifier_reservation(self, content_hash, filename, namespace, doc_id, chunk_count,
                                        source_path=None, context=None):
        self.reservations[self._ident(content_hash, filename, namespace, source_path)]["status"] = "complete"

    def release_identifier(self, content_hash, filename, namespace, source_path=None, context=None):
        self.reservations.pop(self._ident(content_hash, filename, namespace, source_path), None)

    # documents
    def create_document(self, doc_id, filename, namespace, chunk_ids, context=None, **kw):
        self.docs[doc_id] = {"doc_id": doc_id, "filename": filename, "namespace": namespace,
                             "chunk_ids": list(chunk_ids), "status": "active",
                             "source_path": kw.get("source_path"), "content_hash": kw.get("content_hash"),
                             "metadata": kw.get("metadata")}
        return self.docs[doc_id]

    def get_document(self, doc_id, namespace=None, context=None):
        d = self.docs.get(doc_id)
        return dict(d) if d else None

    def soft_delete_document(self, doc_id, namespace, deleted_by=None, delete_reason="user_initiated", context=None):
        d = self.docs[doc_id]
        d["status"], d["deleted_at_ms"] = "deleting", next(self._ms)
        return dict(d)

    def restore_document(self, doc_id, namespace, deleted_at_ms, restored_by=None, context=None):
        d = self.docs[doc_id]
        d["status"] = "active"
        return dict(d)

    def active(self, namespace="ns"):
        return sorted(d["filename"] for d in self.docs.values()
                      if d["namespace"] == namespace and d["status"] == "active")


class Recorder:
    """An ErrorProcessor that records what it was called with."""
    priority = 50

    def __init__(self):
        self.calls = []

    async def on_error(self, exception, context, partial_state):
        from stache_ai.middleware.base import ErrorResult
        self.calls.append((type(exception).__name__, dict(partial_state)))
        return ErrorResult(handled=False)


class RaisingGuard:
    """A guard (e.g. a quota) that raises after the dedup guard has run."""
    priority = 200
    on_error = "reject"

    def __init__(self, exc=None):
        self.exc = exc

    async def validate(self, content, metadata, context):
        if self.exc:
            raise self.exc
        return GuardResult(action="allow")


@pytest.fixture
def index():
    return MemoryIndex()


@pytest.fixture
def pipeline(index, mock_embedding_provider, mock_llm_provider, mock_summaries_provider, mock_insights_provider):
    p = RAGPipeline()
    p.config.dedup_enabled = True
    vec = MagicMock()
    counter = itertools.count()
    vec.insert.side_effect = lambda vectors, texts, metadatas, namespace, context=None: [
        f"v{next(counter)}" for _ in vectors]
    p._embedding_provider = mock_embedding_provider
    p._llm_provider = mock_llm_provider
    p._vectordb_provider = vec
    p._documents_provider = vec
    p._document_index_provider = index
    p._summaries_provider = mock_summaries_provider
    p._insights_provider = mock_insights_provider
    p._enrichers = []
    p._chunk_observers = []
    p._postingest_processors = []
    p._ingest_guards = [DeduplicationGuard()]
    p.recorder = Recorder()
    p._error_processors = [ReingestRecoveryProcessor(), p.recorder]
    return p


def upload(pipeline, tmp_path, name, text, *, folder="x", tmp_name=None, **metadata):
    """Mimics /api/upload: the file sits at a temp path, the real name is in metadata."""
    d = tmp_path / folder
    d.mkdir(exist_ok=True)
    f = d / (tmp_name or name)
    f.write_text(text)
    return pipeline.ingest_file(file_path=str(f), namespace="ns", metadata={"filename": name, **metadata})


async def test_identical_upload_is_skipped(pipeline, index, tmp_path):
    first = await upload(pipeline, tmp_path, "notes.txt", "Quarterly plan for the leadership team.")
    second = await upload(pipeline, tmp_path, "notes.txt", "Quarterly plan for the leadership team.", folder="y")
    assert first["action"] == "ingested_new" and first["content_hash"]
    assert second["action"] == "skipped" and second["doc_id"] == first["doc_id"]
    assert index.active() == ["notes.txt"]


async def test_reupload_after_delete_is_ingested(pipeline, index, tmp_path):
    text = "Module 1 slides: strategy, people and execution."
    first = await upload(pipeline, tmp_path, "m1.txt", text)
    index.soft_delete_document(first["doc_id"], "ns")
    again = await upload(pipeline, tmp_path, "m1.txt", text, folder="y")
    assert again["action"] == "ingested_new" and again["doc_id"] != first["doc_id"]
    assert index.active() == ["m1.txt"]
    # A third identical upload is a duplicate of the re-uploaded copy.
    third = await upload(pipeline, tmp_path, "m1.txt", text, folder="z")
    assert third["action"] == "skipped" and third["doc_id"] == again["doc_id"]


async def test_same_name_different_content_keeps_both(pipeline, index, tmp_path):
    """a/README.md and b/README.md: the web app only sends the base name."""
    a = await upload(pipeline, tmp_path, "README.md", "# Project A\nSetup notes for A.", folder="a",
                     folder_path="a/README.md")
    b = await upload(pipeline, tmp_path, "README.md", "# Project B\nSetup notes for B.", folder="b",
                     folder_path="b/README.md")
    assert a["action"] == b["action"] == "ingested_new"
    assert index.active() == ["README.md", "README.md"]
    assert index.docs[a["doc_id"]]["status"] == "active"


async def test_changed_content_at_same_source_path_replaces(pipeline, index, tmp_path):
    v1 = await upload(pipeline, tmp_path, "plan.md", "# Plan\nversion one", source_path="/home/u/plan.md")
    v2 = await upload(pipeline, tmp_path, "plan.md", "# Plan\nversion two", folder="y",
                      source_path="/home/u/plan.md")
    assert v2["action"] == "ingested_version" and v2["previous_doc_id"] == v1["doc_id"]
    assert index.docs[v1["doc_id"]]["status"] == "deleting"
    assert index.active() == ["plan.md"]


async def test_guard_that_raises_restores_a_replaced_version(pipeline, index, tmp_path):
    """A quota guard rejecting the new version must not leave the old one in trash."""
    v1 = await upload(pipeline, tmp_path, "plan.md", "# Plan\nversion one", source_path="/home/u/plan.md")
    pipeline._ingest_guards.append(RaisingGuard(RuntimeError("over quota")))
    with pytest.raises(RuntimeError, match="over quota"):
        await upload(pipeline, tmp_path, "plan.md", "# Plan\nversion two", folder="y",
                     source_path="/home/u/plan.md")
    assert index.docs[v1["doc_id"]]["status"] == "active"
    assert pipeline.recorder.calls[-1][0] == "RuntimeError"
    assert not pipeline.recorder.calls[-1][1]["vectors_inserted"]


async def test_guards_run_before_enrichers_and_a_reject_costs_nothing(pipeline, index, tmp_path):
    class Block:
        priority, on_error = 10, "reject"

        async def validate(self, content, metadata, context):
            return GuardResult(action="reject", reason="blocked by plan")

    enricher = MagicMock()
    pipeline._enrichers = [enricher]
    pipeline._ingest_guards = [Block()]
    result = await upload(pipeline, tmp_path, "a.txt", "some text to store")
    assert result["action"] == "skipped" and result["reason"] == "blocked by plan"
    enricher.process.assert_not_called()
    pipeline._documents_provider.insert.assert_not_called()
    assert pipeline.recorder.calls[-1][0] == "_IngestionSkipped"
    assert index.docs == {}


async def test_failure_after_insert_cleans_up(pipeline, index, tmp_path):
    pipeline._postingest_processors = [MagicMock()]
    from stache_ai.middleware import chain

    async def boom(**kw):
        raise RuntimeError("summary failed")

    orig = chain.MiddlewareChain.run_postingest
    chain.MiddlewareChain.run_postingest = staticmethod(boom)
    try:
        with pytest.raises(RuntimeError, match="summary failed"):
            await upload(pipeline, tmp_path, "a.txt", "text that gets embedded first")
    finally:
        chain.MiddlewareChain.run_postingest = orig
    name, state = pipeline.recorder.calls[-1]
    assert name == "RuntimeError" and state["vectors_inserted"] and state["chunk_ids"]
    pipeline._documents_provider.delete.assert_called_once()
    assert index.reservations == {}  # identifier released, so a retry is not a "duplicate"
    retry = await upload(pipeline, tmp_path, "a.txt", "text that gets embedded first", folder="y")
    assert retry["action"] == "ingested_new"


async def test_record_uses_the_callers_filename_not_the_temp_name(pipeline, index, tmp_path):
    seen = {}

    class Spy:
        priority, on_error = 300, "reject"

        async def validate(self, content, metadata, context):
            seen["bytes"] = context.custom.get(SOURCE_FILE_BYTES_KEY)
            seen["filename"] = metadata.get("filename")
            return GuardResult(action="allow")

    pipeline._ingest_guards.append(Spy())
    result = await upload(pipeline, tmp_path, "Report Q3.txt", "Revenue grew.", tmp_name="tmpab12.txt")
    doc = index.docs[result["doc_id"]]
    assert doc["filename"] == "Report Q3.txt"
    assert seen == {"bytes": len("Revenue grew."), "filename": "Report Q3.txt"}
    # Internal "_" flags never reach the stored metadata.
    assert not any(k.startswith("_") for k in doc["metadata"])
    chunk_meta = pipeline._documents_provider.insert.call_args.kwargs["metadatas"][0]
    assert chunk_meta["filename"] == "Report Q3.txt"
    assert not any(k.startswith("_") for k in chunk_meta)


async def test_reingest_replaces_a_legacy_record_without_a_hash(pipeline, index, tmp_path):
    """Records written before 0.3.6 by the file path carry no content_hash."""
    old = index.create_document("legacy", "plan.md", "ns", ["v-old"], source_path="/home/u/plan.md")
    old["content_hash"] = None
    new = await upload(pipeline, tmp_path, "plan.md", "# Plan\nversion two", source_path="/home/u/plan.md")
    assert new["action"] == "ingested_version" and new["previous_doc_id"] == "legacy"
    assert index.docs["legacy"]["status"] == "deleting"
