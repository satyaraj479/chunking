"""
Hierarchical (Parent-Child) Chunker  (powered by chonkie)
-----------------------------------------------------------
STRATEGY: Two-level chunking — large "parent" chunks + small "child" chunks.

HOW IT WORKS:
  1. Split each document into large parent chunks using chonkie's RecursiveChunker.
  2. Split each parent into small child chunks with a second RecursiveChunker.
  3. Index ONLY the child chunks in the vector store (small = precise match).
  4. At query time: retrieve child chunks → look up their parent IDs → return
     the larger parent context to the LLM.

WHY USE THIS:
  - Best for Q&A and citation use cases.
  - Confluence KB articles: child chunks match the question closely;
    parent chunks give the LLM enough surrounding context to answer well.
  - SharePoint policy docs: exact clause retrieved, full section sent to LLM.

WHEN TO PREFER THIS:
  - Retrieval precision matters (dense knowledge bases, legal/policy docs).
  - You have a generation step after retrieval (RAG with an LLM reader).
  - Documents are long and surrounding context around a match matters.

TRADE-OFF:
  Parent chunks must be stored separately (ParentStore below).
  The pipeline must hydrate from child → parent before passing to the LLM.
  See the query-time pattern at the bottom of this file.
"""

import uuid
from abc import ABC, abstractmethod

from chonkie import RecursiveChunker, RecursiveRules, RecursiveLevel
from shared.models import Document, Chunk


class BaseChunker(ABC):
    @abstractmethod
    def chunk(self, docs: list[Document]) -> list[Chunk]: ...


def _make_recursive_chunker(chunk_size: int) -> RecursiveChunker:
    rules = RecursiveRules(
        levels=[
            RecursiveLevel(delimiters=["\n\n", "\n", "."], include_delim="prev"),
        ]
    )
    return RecursiveChunker(
        tokenizer="character",
        chunk_size=chunk_size,
        rules=rules,
        min_characters_per_chunk=20,
    )


class ParentStore:
    """
    In-memory store for parent chunks keyed by UUID.

    In production replace with Redis (`parent_id → serialized Chunk`)
    or a Postgres table so parents survive process restarts.
    """

    def __init__(self):
        self._store: dict[str, Chunk] = {}

    def save(self, parent_id: str, chunk: Chunk) -> None:
        self._store[parent_id] = chunk

    def get(self, parent_id: str) -> Chunk | None:
        return self._store.get(parent_id)

    def all_parents(self) -> list[Chunk]:
        return list(self._store.values())

    def __len__(self) -> int:
        return len(self._store)


class HierarchicalChunker(BaseChunker):
    """
    Two-level parent-child chunker.

    Args:
        parent_size:  character size of large context chunks (default 1500).
        child_size:   character size of small indexed chunks (default 300).
        store:        shared ParentStore instance. Pass the same store to
                      your retriever so it can hydrate children → parents.
    """

    def __init__(
        self,
        parent_size: int = 1500,
        child_size: int = 300,
        store: ParentStore | None = None,
    ):
        self._parent_chunker = _make_recursive_chunker(parent_size)
        self._child_chunker = _make_recursive_chunker(child_size)
        self.store = store or ParentStore()

    def chunk(self, docs: list[Document]) -> list[Chunk]:
        """
        Returns CHILD chunks only (these go into the vector store).
        Parent chunks are saved to self.store for later retrieval.
        """
        child_chunks: list[Chunk] = []

        for doc in docs:
            parent_chonkie_chunks = self._parent_chunker.chunk(doc.content)

            for pi, pc in enumerate(parent_chonkie_chunks):
                parent_id = str(uuid.uuid4())

                parent_chunk = Chunk(
                    content=pc.text,
                    chunk_index=pi,
                    metadata={
                        **doc.metadata,
                        "source": doc.source,
                        "chunk_level": "parent",
                        "chunker": "hierarchical",
                        "token_count": pc.token_count,
                    },
                )
                self.store.save(parent_id, parent_chunk)

                child_chonkie_chunks = self._child_chunker.chunk(pc.text)
                for ci, cc in enumerate(child_chonkie_chunks):
                    child_chunks.append(
                        Chunk(
                            content=cc.text,
                            chunk_index=ci,
                            parent_id=parent_id,
                            metadata={
                                **doc.metadata,
                                "source": doc.source,
                                "chunk_level": "child",
                                "chunker": "hierarchical",
                                "parent_index": pi,
                                "token_count": cc.token_count,
                            },
                        )
                    )

        return child_chunks

    def get_parent(self, parent_id: str) -> Chunk | None:
        return self.store.get(parent_id)


# ------------------------------------------------------------------
# EDUCATIONAL NOTE: Query-time hydration pattern
# ------------------------------------------------------------------
#
#  After vector search returns child chunks, hydrate to parents:
#
#    results = vector_store.search(query_embedding, top_k=5)
#    hydrated, seen = [], set()
#    for child in results:
#        pid = child.metadata.get("parent_id")
#        if pid and pid not in seen:
#            parent = chunker.get_parent(pid)
#            if parent:
#                hydrated.append(parent)
#                seen.add(pid)
#
#    # Pass the larger parent chunks to the LLM, not the small children.
#    context = "\n\n".join(c.content for c in hydrated)
#
# ------------------------------------------------------------------
