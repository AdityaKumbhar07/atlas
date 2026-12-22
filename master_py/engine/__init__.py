"""Project Atlas master engine package."""

from master_py.engine.ingestor import IngestResult, ingest_snapshot, stream_snapshot

__all__ = ["IngestResult", "ingest_snapshot", "stream_snapshot"]
