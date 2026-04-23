"""
Markdown Header Chunker  (powered by chonkie)
----------------------------------------------
STRATEGY: Split documents at heading boundaries (H1 / H2 / H3).

HOW IT WORKS:
  1. Use regex to split text at every markdown heading line.
  2. Track the active H1 / H2 / H3 breadcrumb as we walk the sections.
  3. If a section exceeds `max_chunk_size`, sub-split it with chonkie's
     RecursiveChunker so no chunk is ever oversized.

WHY USE THIS:
  Confluence pages and SharePoint wikis are structured with headings.
  Splitting at heading boundaries keeps each chunk topically coherent —
  a "## Authentication" section stays together instead of being sliced
  mid-paragraph. The heading breadcrumb is stored in chunk metadata,
  so you can filter search results by section at query time.

WHEN TO PREFER THIS:
  - Documents have consistent heading structure (wikis, runbooks, specs).
  - You want to filter/facet search results by section heading.
  - Chunks should map 1-to-1 with human-readable sections.

TRADE-OFF:
  Sections vary wildly in length. A 3-word section and a 2000-word
  section both become one chunk (unless max_chunk_size kicks in).
  Sections with no headings are emitted as a single chunk.
"""

import re
from abc import ABC, abstractmethod

from chonkie import RecursiveChunker, RecursiveRules, RecursiveLevel
from shared.models import Document, Chunk


class BaseChunker(ABC):
    @abstractmethod
    def chunk(self, docs: list[Document]) -> list[Chunk]: ...


# Regex that matches H1, H2, or H3 lines at the start of a line
_HEADER_RE = re.compile(r"^(#{1,3})\s+(.+)$", re.MULTILINE)


def _extract_heading_level(line: str) -> tuple[int, str] | None:
    """Return (level, title) for a heading line, or None."""
    m = re.match(r"^(#{1,3})\s+(.+)$", line.strip())
    return (len(m.group(1)), m.group(2).strip()) if m else None


def _split_into_sections(text: str) -> list[dict]:
    """
    Split `text` into sections at H1/H2/H3 boundaries.
    Returns list of dicts: {header_1, header_2, header_3, content}
    """
    # Find all header positions
    splits = [(m.start(), m.group()) for m in _HEADER_RE.finditer(text)]

    if not splits:
        return [{"header_1": "", "header_2": "", "header_3": "", "content": text}]

    sections = []
    breadcrumb: dict[int, str] = {1: "", 2: "", 3: ""}

    for i, (pos, header_line) in enumerate(splits):
        level, title = _extract_heading_level(header_line)  # type: ignore[misc]

        # Advance breadcrumb: clear deeper levels when a parent heading appears
        breadcrumb[level] = title
        if level == 1:
            breadcrumb[2] = breadcrumb[3] = ""
        elif level == 2:
            breadcrumb[3] = ""

        # Content: from this header to the next header (or end of text)
        start = pos
        end = splits[i + 1][0] if i + 1 < len(splits) else len(text)
        content = text[start:end].strip()

        if content:
            sections.append(
                {
                    "header_1": breadcrumb[1],
                    "header_2": breadcrumb[2],
                    "header_3": breadcrumb[3],
                    "content": content,
                }
            )

    return sections


class MarkdownHeaderChunker(BaseChunker):
    """
    Splits documents on H1 / H2 / H3 heading boundaries.

    Each resulting chunk carries metadata:
      header_1, header_2, header_3  — heading breadcrumb
      section_path                  — "H1 > H2 > H3" human-readable trail
      source, title, ...            — forwarded from the Document

    Args:
        max_chunk_size:   cap sections longer than this (chars). Sections
                          exceeding this are sub-split with RecursiveChunker.
        chunk_overlap:    overlap (chars) used by the secondary splitter.
    """

    def __init__(self, max_chunk_size: int = 1500, chunk_overlap: int = 100):
        self.max_chunk_size = max_chunk_size
        # Secondary splitter for oversized sections
        fallback_rules = RecursiveRules(
            levels=[
                RecursiveLevel(delimiters=["\n\n", "\n", "."], include_delim="prev"),
            ]
        )
        self._secondary = RecursiveChunker(
            tokenizer="character",
            chunk_size=max_chunk_size,
            rules=fallback_rules,
            min_characters_per_chunk=20,
        )

    def chunk(self, docs: list[Document]) -> list[Chunk]:
        chunks: list[Chunk] = []

        for doc in docs:
            sections = _split_into_sections(doc.content)

            chunk_idx = 0
            for section in sections:
                section_path = " > ".join(
                    v for v in [section["header_1"], section["header_2"], section["header_3"]] if v
                )
                base_meta = {
                    **doc.metadata,
                    "source": doc.source,
                    "header_1": section["header_1"],
                    "header_2": section["header_2"],
                    "header_3": section["header_3"],
                    "section_path": section_path,
                    "chunker": "markdown_header",
                }

                content = section["content"]

                if len(content) <= self.max_chunk_size:
                    chunks.append(Chunk(content=content, chunk_index=chunk_idx, metadata=base_meta))
                    chunk_idx += 1
                else:
                    # Sub-split long sections, preserving breadcrumb metadata
                    sub_chunks = self._secondary.chunk(content)
                    for sc in sub_chunks:
                        chunks.append(
                            Chunk(
                                content=sc.text,
                                chunk_index=chunk_idx,
                                metadata={**base_meta, "sub_chunk": True},
                            )
                        )
                        chunk_idx += 1

        return chunks
