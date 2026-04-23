"""
Query Router
------------
Handles query-time metadata filtering and overlap deduplication.

This is the retrieval-side complement to the enrichment done at indexing time.

THE CORE PROBLEM THIS SOLVES:
  After everything is normalised to markdown and chunked, your vector store
  holds chunks from:
    - HR/Policies/*.md
    - Engineering/Runbooks/*.md
    - Finance/Reports/*.md
    - Confluence PLATFORM space
    - Confluence HR space

  A user query like "what is the token rotation policy?" can match chunks
  from BOTH the HR security policy AND the Engineering auth runbook — and
  may return 4 redundant chunks from the same Confluence page hierarchy.

  This router provides three patterns to handle that:

  PATTERN 1 — Explicit scope filter
    User (or UI) tells you which folder/space to search.
    Hard-filter by metadata before semantic search.
    Best for: portals where users select a "search scope" dropdown.

  PATTERN 2 — Implicit scope via query classification
    An LLM (or keyword rules) classifies the query topic and maps it to
    a folder/space. No user input needed.
    Best for: chat assistants where you want transparent scoping.

  PATTERN 3 — Overlap deduplication (MMR / source dedup)
    No filtering — search everything, then deduplicate results that come
    from the same source document or are semantically too similar.
    Best for: cross-space search where you want diverse results.
"""

from shared.models import Chunk


# ------------------------------------------------------------------
# Pattern 1: Explicit scope filter
# ------------------------------------------------------------------

class ScopeFilter:
    """
    Builds a metadata filter dict for your vector store query.

    Works with ChromaDB's `where` clause and pgvector's metadata JSONB filters.

    Usage:
        sf = ScopeFilter()
        filters = sf.for_sharepoint_folder("HR")
        results = vector_store.search(query_embedding, top_k=10, filters=filters)
    """

    def for_sharepoint_folder(self, folder_depth_1: str) -> dict:
        """Scope to a top-level SharePoint folder (e.g. "HR", "Engineering")."""
        return {"folder_depth_1": folder_depth_1}

    def for_sharepoint_path(self, folder_path: str) -> dict:
        """Scope to an exact SharePoint folder path (e.g. "HR/Policies")."""
        return {"folder_path": folder_path}

    def for_confluence_space(self, space_key: str) -> dict:
        """Scope to a Confluence space (e.g. "PLATFORM", "HR")."""
        return {"space": space_key}

    def for_source_type(self, source_type: str) -> dict:
        """Scope to 'confluence' or 'sharepoint' only."""
        return {"provenance_type": source_type}

    def combined(self, **kwargs) -> dict:
        """
        Combine multiple filters (all must match — logical AND).

        Example:
            sf.combined(folder_depth_1="HR", provenance_type="sharepoint")
        """
        return {k: v for k, v in kwargs.items() if v}


# ------------------------------------------------------------------
# Pattern 2: Implicit scope via keyword classification
# ------------------------------------------------------------------

# Simple keyword → folder/space mapping.
# Replace with an LLM call for more nuanced routing.
TOPIC_ROUTING_RULES: list[tuple[list[str], dict]] = [
    (["leave", "vacation", "holiday", "pto", "annual leave"],
     {"folder_depth_1": "HR"}),

    (["deploy", "deployment", "rollback", "ci", "pipeline", "release"],
     {"folder_depth_1": "Engineering"}),

    (["revenue", "budget", "p&l", "finance", "quarterly", "expense"],
     {"folder_depth_1": "Finance"}),

    (["token", "oauth", "auth", "authentication", "sso", "identity"],
     {"folder_depth_1": "Engineering"}),

    (["policy", "compliance", "gdpr", "data retention"],
     {"folder_depth_1": "Legal"}),
]


def classify_query(query: str) -> dict | None:
    """
    Returns a metadata filter dict if the query maps to a known topic,
    or None if no confident match (search everything).

    Args:
        query: raw user question

    Returns:
        dict like {"folder_depth_1": "HR"}, or None
    """
    q = query.lower()
    for keywords, filters in TOPIC_ROUTING_RULES:
        if any(kw in q for kw in keywords):
            return filters
    return None  # no confident match → search without filter


# ------------------------------------------------------------------
# Pattern 3: Overlap deduplication
# ------------------------------------------------------------------

def deduplicate_by_source(chunks: list[Chunk], max_per_source: int = 2) -> list[Chunk]:
    """
    Limits results to `max_per_source` chunks from the same source file.

    Prevents a single verbose Confluence page from flooding the top-k
    results and crowding out chunks from other relevant documents.

    Args:
        chunks:         ranked list of retrieved chunks (best first)
        max_per_source: max chunks allowed per unique source URI

    Returns:
        Deduplicated list preserving original rank order.
    """
    seen: dict[str, int] = {}
    result: list[Chunk] = []
    for chunk in chunks:
        src = chunk.metadata.get("source", "__unknown__")
        count = seen.get(src, 0)
        if count < max_per_source:
            result.append(chunk)
            seen[src] = count + 1
    return result


def deduplicate_by_content_similarity(
    chunks: list[Chunk],
    similarity_threshold: float = 0.92,
) -> list[Chunk]:
    """
    Removes chunks whose embeddings are too similar to an already-kept chunk.
    Requires chunks to have embeddings attached (e.g. from EmbeddedChunk.chunk).

    This is the MMR (Maximal Marginal Relevance) lite version — it drops
    near-duplicate content from overlapping Confluence wiki pages.

    Args:
        chunks:               ranked chunks with metadata["embedding"] set
        similarity_threshold: drop chunk if cosine sim to any kept chunk
                              exceeds this (0.92 = very similar content)

    Returns:
        Deduplicated list.
    """
    import math

    def cosine(a: list[float], b: list[float]) -> float:
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        return dot / (na * nb) if na and nb else 0.0

    kept: list[Chunk] = []
    kept_embeddings: list[list[float]] = []

    for chunk in chunks:
        emb = chunk.metadata.get("embedding")
        if emb is None:
            # No embedding available — keep by default
            kept.append(chunk)
            continue

        too_similar = any(
            cosine(emb, ke) >= similarity_threshold for ke in kept_embeddings
        )
        if not too_similar:
            kept.append(chunk)
            kept_embeddings.append(emb)

    return kept


# ------------------------------------------------------------------
# Putting it together — example retrieval pipeline
# ------------------------------------------------------------------

def retrieve(
    query: str,
    query_embedding: list[float],
    vector_store,
    top_k: int = 10,
    explicit_scope: dict | None = None,
    auto_classify: bool = True,
    dedup_per_source: int = 2,
) -> list[Chunk]:
    """
    Full retrieval with optional scoping and deduplication.

    Args:
        query:          raw user question (used for auto-classification)
        query_embedding: embedded query vector
        vector_store:   any object with .search(vector, top_k, filters) -> list[Chunk]
        top_k:          candidates to fetch before dedup
        explicit_scope: metadata filter dict (overrides auto-classify)
        auto_classify:  if True, classify query to infer scope automatically
        dedup_per_source: max chunks per source document (0 = no dedup)

    Returns:
        Final ranked, deduplicated chunk list.
    """
    # Step 1: Determine metadata filter
    filters = explicit_scope
    if filters is None and auto_classify:
        filters = classify_query(query)
        if filters:
            print(f"[QueryRouter] Auto-scoped to: {filters}")
        else:
            print("[QueryRouter] No confident scope — searching all sources")

    # Step 2: Vector search with optional filter
    results: list[Chunk] = vector_store.search(
        vector=query_embedding,
        top_k=top_k,
        filters=filters,
    )

    # Step 3: Source-level deduplication
    if dedup_per_source > 0:
        before = len(results)
        results = deduplicate_by_source(results, max_per_source=dedup_per_source)
        print(f"[QueryRouter] Source dedup: {before} → {len(results)} chunks")

    return results
