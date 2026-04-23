"""
Markdown Enricher
-----------------
Prepends a structured provenance block to each markdown document BEFORE
it reaches the chunker.

WHY THIS MATTERS:
  When everything is normalised to markdown, the chunker only sees text.
  A chunk like "Tokens must be rotated every 90 days" has no inherent
  context about whether it came from HR/Security_Policy or
  Engineering/Auth_Runbook — unless that context is baked into the text.

  Markdown header chunking gives you document-internal breadcrumbs
  (H1 → H2 → H3). But the folder hierarchy, Confluence space, and
  ancestor page chain sit ABOVE the document. This enricher bridges
  that gap in two ways:

  1. Prepends a fenced provenance block at the top of the markdown so
     every downstream chunk inherits it as leading context.
  2. Propagates the same data as chunk metadata for query-time filtering.

EXAMPLE OUTPUT (SharePoint):
  ---
  source: HR/Policies/Leave_Policy
  folder: HR > Policies
  type: sharepoint
  ---

  # Leave Policy
  ## Overview
  ...

EXAMPLE OUTPUT (Confluence):
  ---
  source: Platform > Backend Services > Authentication
  space: PLATFORM
  type: confluence
  ---

  # Authentication
  ## Overview
  ...

The leading `---` block becomes part of the first chunk's content, so
the LLM always sees where the answer came from — even in zero-filter
retrieval (no metadata filtering configured).
"""

from shared.models import Document


class MarkdownEnricher:
    """
    Injects a provenance header into each Document's markdown content.

    Call this right after extraction and right before chunking.
    The enriched Document is a new object — originals are not mutated.

    Args:
        include_in_content: also write provenance into the markdown text
                            (recommended: True). Gives LLMs context even
                            when no metadata filtering is applied.
    """

    def __init__(self, include_in_content: bool = True):
        self.include_in_content = include_in_content

    def enrich(self, docs: list[Document]) -> list[Document]:
        return [self._enrich_one(doc) for doc in docs]

    def _enrich_one(self, doc: Document) -> Document:
        source_type = self._detect_type(doc)
        provenance = self._build_provenance(doc, source_type)

        # Always enrich metadata (for query-time filtering)
        enriched_meta = {
            **doc.metadata,
            "provenance_type": source_type,
            "provenance_label": provenance["label"],
        }

        # Optionally prepend a fenced block into the markdown text
        content = doc.content
        if self.include_in_content:
            fence = self._build_fence(provenance)
            content = fence + "\n\n" + doc.content

        return Document(content=content, source=doc.source, metadata=enriched_meta)

    # ------------------------------------------------------------------

    def _detect_type(self, doc: Document) -> str:
        if doc.source.startswith("confluence://"):
            return "confluence"
        if doc.source.startswith("sharepoint://"):
            return "sharepoint"
        return "local"

    def _build_provenance(self, doc: Document, source_type: str) -> dict:
        meta = doc.metadata

        if source_type == "confluence":
            # Ancestors come from ConfluenceExtractor as a list
            ancestors: list[str] = meta.get("ancestors", [])
            title: str = meta.get("title", "")
            space: str = meta.get("space", "")
            breadcrumb = " > ".join(ancestors + [title]) if ancestors else title
            return {
                "label": breadcrumb,
                "lines": [
                    f"source: {breadcrumb}",
                    f"space: {space}",
                    "type: confluence",
                ],
            }

        if source_type == "sharepoint":
            folder_path: str = meta.get("folder_path", "")
            file_name: str = meta.get("file_name", "")
            # Build a readable trail: "HR > Policies > Leave_Policy"
            parts = [p for p in folder_path.split("/") if p] + [file_name.rsplit(".", 1)[0]]
            breadcrumb = " > ".join(parts)
            return {
                "label": breadcrumb,
                "lines": [
                    f"source: {breadcrumb}",
                    f"folder: {folder_path}",
                    "type: sharepoint",
                ],
            }

        # Local / unknown
        return {
            "label": doc.source,
            "lines": [f"source: {doc.source}", "type: local"],
        }

    @staticmethod
    def _build_fence(provenance: dict) -> str:
        body = "\n".join(provenance["lines"])
        return f"---\n{body}\n---"
