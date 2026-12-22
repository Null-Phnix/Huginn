"""
Huginn Research Memory: what earlier research found, kept on disk and searched by meaning.

It uses ChromaDB without a server. The texts are embedded by Chroma's default
model, which is downloaded once at the first use (about 80 MB).
"""

import asyncio
import hashlib
import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from .errors import HuginnRuntimeError
from .masking import GivenAddresses
from .private_files import make_own_folder

logger = logging.getLogger(__name__)

# Chroma shares one store for each folder in a process, and breaks it when two threads open it at once.
_opening = threading.Lock()


def _embedding_function():
    from chromadb.utils.embedding_functions import DefaultEmbeddingFunction

    return DefaultEmbeddingFunction()


def _id(*parts: str) -> str:
    """The same id for the same text in every process."""
    return hashlib.sha256("\n".join(parts).encode("utf-8", "replace")).hexdigest()[:32]


class ResearchMemory:
    """
    The findings, citations and summaries of all research reports.

    Every method runs Chroma in a thread, because embedding takes a while and
    other requests wait for the loop. They raise when the store fails.
    """

    def __init__(self, data_dir: Optional[str] = None, collection_name: str = "huginn_research"):
        self.data_dir = data_dir or os.path.expanduser("~/.huginn/vector_db")
        self.collection_name = collection_name
        self._collection: Optional[Any] = None

    def _open(self) -> Any:
        with _opening:
            if self._collection is None:
                # Imported late, because it starts a thread and takes a second.
                try:
                    import chromadb
                except ImportError as exc:
                    raise HuginnRuntimeError("Research memory needs the package chromadb") from exc
                make_own_folder(self.data_dir)
                self._collection = chromadb.PersistentClient(path=self.data_dir).get_or_create_collection(
                    name=self.collection_name,
                    embedding_function=_embedding_function(),
                    metadata={"hnsw:space": "cosine"},
                )
            return self._collection

    async def store_research(self, report: Any, given: Iterable[str] = ()) -> str:
        """Keep a ResearchReport with its findings and citations. Returns its id.

        The secrets in the *given* addresses, which a caller sent and no search found, are not kept.
        """
        now = datetime.now(timezone.utc).isoformat()
        report_id = _id(report.query, now)
        common = {"report_id": report_id, "stored_at": now}
        items: Dict[str, tuple[str, Dict[str, Any]]] = {}
        for finding in report.findings:
            items[_id(report_id, "finding", finding.claim)] = (
                finding.claim[:2000],
                {
                    **common,
                    "type": "finding",
                    "topic": finding.topic,
                    "confidence": finding.confidence,
                    "sources": json.dumps([c.url for c in finding.supporting_citations[:5]]),
                },
            )
        for citation in report.citations:
            if citation.quote:
                items[_id(report_id, "citation", citation.url, citation.quote)] = (
                    citation.quote[:2000],
                    {
                        **common,
                        "type": "citation",
                        "url": citation.url,
                        "title": citation.title[:200],
                        "domain": citation.domain,
                        "relevance": citation.relevance_score,
                    },
                )
        items[report_id] = (
            f"{report.query}\n\n{report.summary}"[:4000],
            {
                **common,
                "type": "report_summary",
                "query": report.query[:200],
                "findings_count": len(report.findings),
                "citations_count": len(report.citations),
                "confidence": report.confidence,
            },
        )

        addresses = GivenAddresses(given)

        def write() -> None:
            self._open().upsert(
                ids=list(items),
                documents=[addresses.hide(text) for text, _ in items.values()],
                metadatas=[addresses.hide_values(metadata, ("type", "report_id", "stored_at")) for _, metadata in items.values()],
            )

        await asyncio.to_thread(write)
        return report_id

    async def query(
        self,
        query_text: str,
        n_results: int = 5,
        min_relevance: float = 0.0,
        filter_type: Optional[str] = None,
        report_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        What was found that is closest in meaning to a text, the closest first.

        Args:
            query_text: Any text
            n_results: Max results to return
            min_relevance: Leave out results under this relevance (0 to 1)
            filter_type: Only "finding", "citation" or "report_summary"
            report_id: Only results from this report

        Returns:
            Dicts with id, text, metadata, distance and relevance
        """
        wanted = [{name: value} for name, value in (("type", filter_type), ("report_id", report_id)) if value]
        where = {"$and": wanted} if len(wanted) > 1 else (wanted[0] if wanted else None)
        found = await asyncio.to_thread(
            lambda: self._open().query(query_texts=[query_text], n_results=n_results, where=where)
        )
        results = [
            {
                "id": key,
                "text": text,
                "metadata": metadata,
                "distance": distance,
                "relevance": min(max(1.0 - distance, 0.0), 1.0),
            }
            for key, text, metadata, distance in zip(
                *(found[name][0] for name in ("ids", "documents", "metadatas", "distances"))
            )
        ]
        return [result for result in results if result["relevance"] >= min_relevance]

    async def get_related_topics(self, topic: str, n_results: int = 10) -> List[str]:
        """The topics of the findings that are closest to a topic, without itself."""
        results = await self.query(topic, n_results=n_results, filter_type="finding")
        topics = {result["metadata"].get("topic", "") for result in results}
        return sorted(t for t in topics if t and t.lower() != topic.lower())

    async def get_all_reports(self) -> List[Dict[str, Any]]:
        """What is known about each stored report, the newest first."""
        found = await asyncio.to_thread(
            lambda: self._open().get(where={"type": "report_summary"}, include=["metadatas"])
        )
        reports = [
            {
                "id": metadata["report_id"],
                "query": metadata["query"],
                "confidence": metadata["confidence"],
                "findings": metadata["findings_count"],
                "citations": metadata["citations_count"],
                "stored_at": metadata["stored_at"],
            }
            for metadata in found["metadatas"]
        ]
        return sorted(reports, key=lambda report: report["stored_at"], reverse=True)

    async def delete_report(self, report_id: str) -> int:
        """Remove a report with all it holds. Returns how many items it had, 0 for an unknown one."""

        def remove() -> int:
            collection = self._open()
            ids = collection.get(where={"report_id": report_id}, include=[])["ids"]
            if ids:
                collection.delete(ids=ids)
            return len(ids)

        return await asyncio.to_thread(remove)
