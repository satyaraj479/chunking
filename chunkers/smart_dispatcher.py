"""
Smart Chunker Dispatcher
-------------------------
Automatically selects the right chunking strategy per document using
a two-step decision process:

  Step 1 — Source type gate
    confluence://  →  always markdown_header (Confluence has reliable headings)

  Step 2 — Header density check on the converted markdown
    Counts the ratio of heading lines (# / ## / ###) to total lines.
    If density exceeds the per-format threshold → markdown_header.
    If not → falls back to hierarchical or semantic depending on file type.

    File type   Header-rich path         Header-poor path
    ─────────────────────────────────────────────────────────
    .md         markdown_header          markdown_header (always)
    .html/.htm  markdown_header          markdown_header (always)
    .docx       markdown_header          hierarchical
    .pdf        markdown_header          semantic
    .txt        semantic                 semantic (always)
    unknown     markdown_header          hierarchical

WHY HEADER DENSITY MATTERS:
  When converting .docx → markdown, whether headings survive depends
  entirely on whether authors used Word Heading styles (Heading 1/2/3)
  or just bolded text and enlarged fonts. The converter cannot distinguish
  bold-as-heading from bold-as-emphasis. Header density lets the pipeline
  self-correct at runtime rather than assuming good authoring practice.

  Same for PDFs: digital PDFs sometimes preserve structure; scanned/OCR
  output is always flat prose. Density detects this automatically.
"""

from shared.models import Document, Chunk
from chunkers.markdown_header_chunker import MarkdownHeaderChunker
from chunkers.semantic_chunker import SemanticSimilarityChunker
from chunkers.hierarchical_chunker import HierarchicalChunker, ParentStore


# ---------------------------------------------------------------------------
# Header density thresholds
# Each value is the minimum ratio of heading lines to total lines required
# to trust that the markdown has enough structure for header-based splitting.
# ---------------------------------------------------------------------------
HEADER_DENSITY_THRESHOLDS: dict[str, float] = {
    "md":   0.01,   # .md files: very low bar — even sparse headings are intentional
    "html": 0.01,
    "htm":  0.01,
    "docx": 0.02,   # Word: require at least ~1 heading per 50 lines
    "pdf":  0.03,   # PDF: stricter — conversion is lossier, require denser headings
    "txt":  99.0,   # Plain text: never use header chunking (threshold unreachable)
}

# Fallback strategy when header density is too low, keyed by file extension
LOW_DENSITY_FALLBACK: dict[str, str] = {
    "md":   "markdown_header",   # .md with no headers is unusual — keep strategy
    "html": "markdown_header",
    "htm":  "markdown_header",
    "docx": "hierarchical",      # flat Word doc → parent-child for context
    "pdf":  "semantic",          # flat PDF → find topic shifts by embedding
    "txt":  "semantic",          # plain text → always semantic
}

DEFAULT_FALLBACK = "hierarchical"   # for unknown extensions


def detect_chunking_strategy(markdown: str, file_ext: str) -> str:
    """
    Inspect the converted markdown content and return the best chunking strategy.

    Decision logic:
      1. Count lines that start with a markdown heading marker (# / ## / ###).
      2. Compute density = heading_lines / total_lines.
      3. Compare against the per-format threshold.
      4. If density >= threshold → "markdown_header".
         If density <  threshold → LOW_DENSITY_FALLBACK[file_ext].

    Args:
        markdown:  the converted markdown text for one document.
        file_ext:  file extension without dot, e.g. "docx", "pdf", "md".

    Returns:
        One of: "markdown_header" | "hierarchical" | "semantic"
    """
    ext = file_ext.lower().lstrip(".")
    lines = markdown.splitlines()
    total = max(len(lines), 1)
    heading_lines = sum(1 for ln in lines if ln.startswith("#"))
    density = heading_lines / total

    threshold = HEADER_DENSITY_THRESHOLDS.get(ext, 0.02)
    if density >= threshold:
        return "markdown_header"

    return LOW_DENSITY_FALLBACK.get(ext, DEFAULT_FALLBACK)


class SmartDispatcher:
    """
    Routes each Document to the right chunker automatically.

    Decision order per document:
      1. Confluence source URI  →  always markdown_header.
      2. .md / .html            →  always markdown_header.
      3. .txt                   →  always semantic.
      4. .docx / .pdf / unknown →  header density check on converted markdown
                                   → markdown_header OR fallback strategy.

    All chunks carry a `strategy` and `strategy_reason` metadata key so
    you can audit which decision was made for each document.

    Args:
        markdown_header_kwargs:  kwargs forwarded to MarkdownHeaderChunker.
        semantic_kwargs:         kwargs forwarded to SemanticSimilarityChunker.
        hierarchical_kwargs:     kwargs forwarded to HierarchicalChunker.
        overrides:               hard-override map {ext: strategy} that skips
                                 the density check entirely.
                                 e.g. {"pdf": "semantic"} forces semantic for all PDFs.
        shared_parent_store:     ParentStore shared with your retriever so parent
                                 chunks can be hydrated at query time.
    """

    # Extensions where we always trust headings (no density check needed)
    _ALWAYS_MARKDOWN_HEADER = {"md", "html", "htm"}
    # Extensions where we always use semantic (no density check needed)
    _ALWAYS_SEMANTIC = {"txt"}

    def __init__(
        self,
        markdown_header_kwargs: dict | None = None,
        semantic_kwargs: dict | None = None,
        hierarchical_kwargs: dict | None = None,
        overrides: dict[str, str] | None = None,
        shared_parent_store: ParentStore | None = None,
    ):
        self._overrides = {k.lower().lstrip("."): v for k, v in (overrides or {}).items()}
        self._chunkers: dict[str, object] = {}
        self._mk_kwargs = markdown_header_kwargs or {}
        self._sem_kwargs = semantic_kwargs or {}
        self._hier_kwargs = hierarchical_kwargs or {}
        self._parent_store = shared_parent_store or ParentStore()

    # ------------------------------------------------------------------
    # Strategy selection
    # ------------------------------------------------------------------

    def _pick_strategy(self, doc: Document) -> tuple[str, str]:
        """
        Returns (strategy, reason) for a document.
        `reason` is a short string logged into chunk metadata for auditability.
        """
        # Gate 0: hard override
        ext = doc.metadata.get("file_ext", "").lower().lstrip(".")
        if ext in self._overrides:
            return self._overrides[ext], f"override:{ext}"

        # Gate 1: Confluence always has reliable headings
        if doc.source.startswith("confluence://"):
            return "markdown_header", "confluence_source"

        # Gate 2: .md / .html — always trust headings
        if ext in self._ALWAYS_MARKDOWN_HEADER:
            return "markdown_header", f"always_markdown:{ext}"

        # Gate 3: .txt — never has headings
        if ext in self._ALWAYS_SEMANTIC:
            return "semantic", f"always_semantic:{ext}"

        # Gate 4: density check for .docx, .pdf, unknown
        strategy = detect_chunking_strategy(doc.content, ext)
        reason = f"density_check:{ext}→{strategy}"
        return strategy, reason

    # ------------------------------------------------------------------
    # Chunker factory (lazy init)
    # ------------------------------------------------------------------

    def _get_chunker(self, strategy: str):
        if strategy not in self._chunkers:
            if strategy == "markdown_header":
                self._chunkers[strategy] = MarkdownHeaderChunker(**self._mk_kwargs)
            elif strategy == "semantic":
                self._chunkers[strategy] = SemanticSimilarityChunker(**self._sem_kwargs)
            elif strategy == "hierarchical":
                self._chunkers[strategy] = HierarchicalChunker(
                    store=self._parent_store, **self._hier_kwargs
                )
            else:
                raise ValueError(f"Unknown strategy: {strategy!r}")
        return self._chunkers[strategy]

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def chunk(self, docs: list[Document]) -> list[Chunk]:
        """
        Chunk all documents, routing each to the correct strategy.

        Every returned chunk has two extra metadata keys:
          strategy        — which chunker was used
          strategy_reason — why that chunker was chosen (for auditing)
        """
        all_chunks: list[Chunk] = []
        log: list[tuple[str, str, str, int]] = []   # (source, ext, strategy, n_chunks)

        for doc in docs:
            strategy, reason = self._pick_strategy(doc)
            chunker = self._get_chunker(strategy)
            chunks = chunker.chunk([doc])

            for c in chunks:
                c.metadata["strategy"] = strategy
                c.metadata["strategy_reason"] = reason
            all_chunks.extend(chunks)

            ext = doc.metadata.get("file_ext", "?")
            log.append((doc.source.split("/")[-1], ext, strategy, len(chunks)))

        # Summary table
        print("\n[SmartDispatcher] Routing decisions:")
        print(f"  {'File':<40} {'Ext':<6} {'Strategy':<20} Chunks")
        print(f"  {'─'*40} {'─'*6} {'─'*20} {'─'*6}")
        for fname, ext, strat, n in log:
            print(f"  {fname:<40} {ext:<6} {strat:<20} {n}")

        strategy_totals: dict[str, int] = {}
        for _, _, s, n in log:
            strategy_totals[s] = strategy_totals.get(s, 0) + n
        print(f"\n  Totals: {strategy_totals}  |  Grand total: {len(all_chunks)} chunks\n")

        return all_chunks

    @property
    def parent_store(self) -> ParentStore:
        """Shared store for hierarchical parent chunk hydration at query time."""
        return self._parent_store
