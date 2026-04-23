"""
Semantic Chunker  (powered by chonkie)
----------------------------------------
STRATEGY: Find natural breakpoints using sentence-embedding similarity.

HOW IT WORKS:
  1. Split text into sentences.
  2. Embed each sentence with a SentenceTransformer (or model2vec) model.
  3. Compute cosine similarity between consecutive sentence embeddings.
  4. Where similarity drops sharply (a topic shift), insert a chunk boundary.

chonkie's SemanticChunker also applies a Savitzky-Golay smoothing filter to
the similarity curve so short noisy drops don't cause spurious splits.

WHY USE THIS:
  - Long-form Confluence engineering docs that mix topics within a section.
  - SharePoint Word documents with dense, unstructured prose.
  - When heading-based splitting still produces topically mixed chunks.

WHEN TO PREFER THIS:
  - Prose-heavy documents without consistent heading structure.
  - Documents translated from other systems with inconsistent markdown.
  - High recall matters more than low latency (embedding costs CPU/GPU time).

TRADE-OFF:
  Slower than rule-based splitters. On CPU, use a lightweight model like
  `minishlab/potion-base-8M` (model2vec) for near-instant embeddings.
  On GPU/MPS, `all-MiniLM-L6-v2` gives better boundary detection.

THRESHOLD TUNING:
  `threshold` controls split sensitivity (0.0–1.0).
    Lower  → more splits  (fine-grained, more topic boundaries found)
    Higher → fewer splits (only the sharpest topic shifts trigger a split)
  Start at 0.5 and adjust based on average chunk count for your domain.
"""

from abc import ABC, abstractmethod

from chonkie import SemanticChunker as ChonkieSemanticChunker
from shared.models import Document, Chunk


class BaseChunker(ABC):
    @abstractmethod
    def chunk(self, docs: list[Document]) -> list[Chunk]: ...


class SemanticSimilarityChunker(BaseChunker):
    """
    Chunks documents by detecting semantic topic shifts.

    Args:
        embedding_model: HuggingFace model name or a chonkie-compatible
                         embeddings object.
                         Fast CPU option:  "minishlab/potion-base-8M"  (model2vec)
                         Better quality:   "all-MiniLM-L6-v2"          (sentence-transformers)
        threshold:       Similarity threshold for splitting (0.0–1.0).
                         Default 0.5 — split when consecutive sentence
                         similarity drops below this value.
        chunk_size:      Maximum token count per chunk (hard cap, applied
                         after semantic splitting).
        min_sentences:   Minimum sentences to accumulate before allowing a split.
    """

    def __init__(
        self,
        embedding_model: str = "minishlab/potion-base-8M",
        threshold: float = 0.5,
        chunk_size: int = 512,
        min_sentences: int = 1,
    ):
        self.model_name = embedding_model
        self._chunker = ChonkieSemanticChunker(
            embedding_model=embedding_model,
            threshold=threshold,
            chunk_size=chunk_size,
            min_sentences_per_chunk=min_sentences,
        )

    def chunk(self, docs: list[Document]) -> list[Chunk]:
        chunks: list[Chunk] = []

        for doc in docs:
            chonkie_chunks = self._chunker.chunk(doc.content)

            for i, cc in enumerate(chonkie_chunks):
                chunks.append(
                    Chunk(
                        content=cc.text,
                        chunk_index=i,
                        metadata={
                            **doc.metadata,
                            "source": doc.source,
                            "chunker": "semantic",
                            "embedding_model": self.model_name,
                            "token_count": cc.token_count,
                            "start_index": cc.start_index,
                            "end_index": cc.end_index,
                            "total_chunks_in_doc": len(chonkie_chunks),
                        },
                    )
                )

        return chunks


# ------------------------------------------------------------------
# EDUCATIONAL NOTE: chonkie's similarity smoothing
# ------------------------------------------------------------------
#
#  Before thresholding, chonkie applies a Savitzky-Golay filter to the
#  raw similarity scores. This smooths out noisy one-sentence dips that
#  don't represent real topic changes (e.g. a transition sentence between
#  two related ideas).
#
#  `filter_window` (default 3) and `filter_polyorder` (default 2) control
#  the smoother. A larger window = smoother curve = fewer splits overall.
#  You can pass these to SemanticChunker if you need finer control.
# ------------------------------------------------------------------
