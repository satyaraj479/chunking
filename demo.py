"""
demo.py — compare all three chunking strategies side-by-side
-------------------------------------------------------------
Run with sample text (no Confluence/SharePoint credentials needed):
  python demo.py

To test with real sources, set env vars and pass --source confluence or sharepoint.
"""

import argparse
import textwrap
from shared.models import Document
from chunkers.markdown_header_chunker import MarkdownHeaderChunker
from chunkers.semantic_chunker import SemanticSimilarityChunker
from chunkers.hierarchical_chunker import HierarchicalChunker
from chunkers.smart_dispatcher import SmartDispatcher
from extractors.markdown_enricher import MarkdownEnricher
from retrieval.query_router import classify_query, deduplicate_by_source, ScopeFilter


# ------------------------------------------------------------------
# Sample document that mimics a Confluence / SharePoint wiki page
# ------------------------------------------------------------------
SAMPLE_CONFLUENCE_PAGE = """\
# Authentication Service

## Overview

The authentication service handles all login, token issuance, and session management
for the platform. It is built on OAuth 2.0 and OpenID Connect standards.

All client applications must integrate with this service to obtain access tokens
before calling any downstream APIs.

## Getting Started

### Prerequisites

Before integrating, you need:
- A registered client application (contact the Platform team)
- A valid client ID and secret
- Network access to auth.internal on port 443

### Quickstart

Send a POST request to `/oauth/token` with your client credentials:

```
POST /oauth/token
Content-Type: application/x-www-form-urlencoded

grant_type=client_credentials&client_id=YOUR_ID&client_secret=YOUR_SECRET
```

A successful response returns an access token valid for 3600 seconds.

## Token Validation

Downstream services validate tokens by calling the `/introspect` endpoint.
The response includes the token's scopes and the associated user identity.

Never validate tokens locally by decoding the JWT — always call introspect.
Token signing keys rotate every 90 days and local validation will break.

## Error Handling

| HTTP Status | Meaning                  | Action                        |
|-------------|--------------------------|-------------------------------|
| 401         | Token expired or invalid | Re-authenticate               |
| 403         | Insufficient scope       | Request additional permissions|
| 429         | Rate limited             | Back off and retry            |

## Security Considerations

All token requests must use TLS 1.2 or higher. Tokens must not be logged or
included in URLs. Client secrets must be rotated every 180 days per the
security policy (see: Security Runbook > Credential Rotation).

## Troubleshooting

If you receive a 401 despite having a recent token, check the system clock on
your host. Token validation requires NTP synchronization within ±30 seconds.
"""


def make_sample_docs() -> list[Document]:
    return [
        Document(
            content=SAMPLE_CONFLUENCE_PAGE,
            source="confluence://PLATFORM/page-001",
            metadata={"title": "Authentication Service", "space": "PLATFORM"},
        )
    ]


# ------------------------------------------------------------------
# Display helpers
# ------------------------------------------------------------------

def print_chunks(strategy_name: str, chunks, show_content_chars: int = 200):
    sep = "─" * 72
    print(f"\n{'═' * 72}")
    print(f"  STRATEGY: {strategy_name}   ({len(chunks)} chunks)")
    print(f"{'═' * 72}")
    for c in chunks:
        print(f"\n  [Chunk {c.chunk_index}]  parent_id={c.parent_id or 'None'}")
        # Show selected metadata keys
        for key in ["section_path", "header_1", "header_2", "header_3",
                    "chunk_level", "embedding_model"]:
            if key in c.metadata and c.metadata[key]:
                print(f"    {key}: {c.metadata[key]}")
        print(f"  {sep}")
        preview = c.content.replace("\n", " ")[:show_content_chars]
        print(textwrap.fill(f"  {preview}...", width=72))
        print(f"  (length: {len(c.content)} chars)")


# ------------------------------------------------------------------
# Main
# ------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Chunking strategy demo")
    parser.add_argument(
        "--strategy",
        choices=["markdown", "semantic", "hierarchical", "dispatcher", "enrichment", "all"],
        default="all",
        help="Which strategy to demonstrate (default: all)",
    )
    parser.add_argument(
        "--source",
        choices=["sample", "confluence", "sharepoint"],
        default="sample",
        help="Data source to use (default: sample)",
    )
    args = parser.parse_args()

    # --- Load documents ---
    if args.source == "confluence":
        from extractors.confluence_extractor import ConfluenceExtractor
        import os
        extractor = ConfluenceExtractor(space_key=os.environ["CONFLUENCE_SPACE"])
        docs = extractor.extract()
    elif args.source == "sharepoint":
        from extractors.sharepoint_extractor import SharePointExtractor
        import os
        extractor = SharePointExtractor(
            drive_id=os.environ["SHAREPOINT_DRIVE_ID"],
            folder_path=os.environ.get("SHAREPOINT_FOLDER", "/"),
        )
        docs = extractor.extract()
    else:
        docs = make_sample_docs()
        print(f"Using built-in sample document ({len(SAMPLE_CONFLUENCE_PAGE)} chars)")

    # --- Run selected strategies ---
    run_all = args.strategy == "all"

    if run_all or args.strategy == "markdown":
        chunker = MarkdownHeaderChunker(max_chunk_size=1500)
        chunks = chunker.chunk(docs)
        print_chunks("Markdown Header Chunking", chunks)

    if run_all or args.strategy == "hierarchical":
        chunker = HierarchicalChunker(parent_size=1500, child_size=300)
        chunks = chunker.chunk(docs)
        print_chunks("Hierarchical (Parent-Child) Chunking", chunks)
        print("\n  NOTE: Only child chunks are shown (these go into the vector store).")
        print("  At query time, retrieve children → hydrate to parents for LLM context.")

    if run_all or args.strategy == "semantic":
        print("\nLoading semantic chunker (downloads model on first run ~80 MB)...")
        chunker = SemanticSimilarityChunker(
            embedding_model="minishlab/potion-base-8M",
            threshold=0.3,   # lower = more splits on this short sample
        )
        chunks = chunker.chunk(docs)
        print_chunks("Semantic Similarity Chunking", chunks)

    if run_all or args.strategy == "dispatcher":
        _demo_smart_dispatcher()

    if run_all or args.strategy == "enrichment":
        _demo_enrichment_and_routing()


def _demo_enrichment_and_routing():
    """
    Shows the full pipeline your workplace uses:
      Extract → normalise to markdown → ENRICH → chunk → (query routing)

    Demonstrates how folder/space context survives into chunks even after
    everything is flattened to markdown.
    """
    sep = "─" * 72

    # Simulate documents already normalised to markdown (as per your pipeline)
    raw_docs = [
        Document(
            content="# Token Rotation Policy\n\nAll tokens must be rotated every 90 days.\n\n"
                    "## Scope\n\nThis applies to all service accounts and client credentials.",
            source="sharepoint://drive1/Engineering/Security/token_rotation.md",
            metadata={
                "file_name": "token_rotation.md",
                "file_ext": "md",
                "folder_path": "Engineering/Security",
                "folder_depth_1": "Engineering",
                "folder_depth_2": "Security",
            },
        ),
        Document(
            content="# Token Rotation Policy\n\nCredentials must be refreshed every 180 days.\n\n"
                    "## Who is responsible\n\nThe IT Security team owns enforcement.",
            source="confluence://HR/page-555",
            metadata={
                "title": "Token Rotation Policy",
                "space": "HR",
                "ancestors": ["Security Guidelines"],
                "page_id": "555",
            },
        ),
        Document(
            content="# Annual Leave Policy\n\nEmployees are entitled to 20 days per year.\n\n"
                    "## Approval Process\n\nLeave must be approved by the line manager.",
            source="sharepoint://drive1/HR/Policies/leave_policy.md",
            metadata={
                "file_name": "leave_policy.md",
                "file_ext": "md",
                "folder_path": "HR/Policies",
                "folder_depth_1": "HR",
                "folder_depth_2": "Policies",
            },
        ),
    ]

    print(f"\n{'═' * 72}")
    print("  ENRICHMENT + QUERY ROUTING DEMO")
    print(f"{'═' * 72}")
    print("\n  Step 1: Enrich — inject provenance into markdown before chunking")
    print(f"  {sep}")

    enricher = MarkdownEnricher(include_in_content=True)
    enriched_docs = enricher.enrich(raw_docs)

    for doc in enriched_docs:
        print(f"\n  Source: {doc.source}")
        print(f"  Provenance label: {doc.metadata['provenance_label']}")
        # Show just the injected fence block
        first_block = doc.content.split("\n\n")[0]
        print(f"  Injected block:\n    " + first_block.replace("\n", "\n    "))

    print(f"\n\n  Step 2: Chunk enriched markdown with MarkdownHeaderChunker")
    print(f"  {sep}")

    chunker = MarkdownHeaderChunker(max_chunk_size=1500)
    all_chunks = chunker.chunk(enriched_docs)

    print(f"\n  {'Source file':<45} {'section_path':<35} chars")
    print(f"  {sep}")
    for c in all_chunks:
        src = c.metadata.get("source", "?").split("/")[-1]
        section = c.metadata.get("section_path", "(root)")
        print(f"  {src:<45} {section:<35} {len(c.content)}")

    print(f"\n\n  Step 3: Query routing — same query, different scoping strategies")
    print(f"  {sep}")

    test_queries = [
        "what is the token rotation policy?",
        "how many days of leave do I get?",
        "what is the deployment approval process?",
    ]

    sf = ScopeFilter()
    for q in test_queries:
        auto_filter = classify_query(q)
        scoped_chunks = [
            c for c in all_chunks
            if auto_filter is None or all(
                c.metadata.get(k) == v for k, v in auto_filter.items()
            )
        ]
        deduped = deduplicate_by_source(scoped_chunks, max_per_source=1)

        print(f"\n  Query: \"{q}\"")
        print(f"  Auto-scope filter: {auto_filter or 'none (search all)'}")
        print(f"  Chunks before dedup: {len(scoped_chunks)}  →  after dedup: {len(deduped)}")
        for c in deduped[:3]:
            src = c.metadata.get("source", "?").split("/")[-1]
            section = c.metadata.get("section_path", "?")
            provenance = c.metadata.get("provenance_label", "?")
            print(f"    [{src}] [{section}] — from: {provenance}")

    print(f"""
  KEY INSIGHT (for your pipeline):
  ─────────────────────────────────
  1. Markdown header chunking gives DOCUMENT-INTERNAL breadcrumbs (H1→H2→H3).
  2. MarkdownEnricher gives ABOVE-DOCUMENT context (folder, space, ancestors)
     baked into both chunk content and metadata.
  3. The "token rotation" overlap (SharePoint Engineering vs Confluence HR)
     is handled at QUERY TIME via source deduplication — not at chunk time.
  4. Auto-classify maps query keywords → folder scope, so "leave" queries
     never return Engineering results even without explicit user filtering.
""")


def _demo_smart_dispatcher():
    """
    Simulate a SharePoint folder tree with mixed file types.
    The SmartDispatcher picks the right chunker per document automatically.
    Folder hierarchy is preserved in chunk metadata, not in chunking logic.
    """
    from shared.models import Document

    # Simulated SharePoint documents from different folders
    sample_docs = [
        Document(
            content=SAMPLE_CONFLUENCE_PAGE,
            source="sharepoint://drive1/HR/Policies/leave_policy.md",
            metadata={
                "file_name": "leave_policy.md",
                "file_ext": "md",
                "folder_path": "HR/Policies",
                "folder_depth_1": "HR",
                "folder_depth_2": "Policies",
                "folder_depth_3": "",
            },
        ),
        Document(
            content=(
                "This document outlines the software deployment process. "
                "All production releases must go through a code review. "
                "The CI pipeline runs unit tests automatically. "
                "Deployments require sign-off from the engineering lead. "
                "Rollbacks are triggered manually via the deploy dashboard. "
                "Each release is tagged in Git with the version number."
            ),
            source="sharepoint://drive1/Engineering/Runbooks/deploy_guide.pdf",
            metadata={
                "file_name": "deploy_guide.pdf",
                "file_ext": "pdf",
                "folder_path": "Engineering/Runbooks",
                "folder_depth_1": "Engineering",
                "folder_depth_2": "Runbooks",
                "folder_depth_3": "",
            },
        ),
        Document(
            content=(
                "Q1 2026 Financial Summary. Revenue was $4.2M, up 12% YoY. "
                "Operating costs were $2.8M. Net margin improved to 33%. "
                "The APAC region led growth at 28% QoQ. "
                "EU revenue declined 4% due to regulatory headwinds."
            ),
            source="sharepoint://drive1/Finance/Reports/Q1_2026.txt",
            metadata={
                "file_name": "Q1_2026.txt",
                "file_ext": "txt",
                "folder_path": "Finance/Reports",
                "folder_depth_1": "Finance",
                "folder_depth_2": "Reports",
                "folder_depth_3": "",
            },
        ),
    ]

    sep = "─" * 72
    print(f"\n{'═' * 72}")
    print("  SMART DISPATCHER — mixed SharePoint folder tree")
    print(f"{'═' * 72}")
    print("""
  Folder tree:
    drive1/
    ├── HR/Policies/leave_policy.md      → MarkdownHeaderChunker
    ├── Engineering/Runbooks/deploy.pdf  → HierarchicalChunker
    └── Finance/Reports/Q1_2026.txt      → SemanticSimilarityChunker

  Folder path is stored in metadata (folder_depth_1, folder_depth_2, folder_path)
  for query-time filtering — it does NOT change the chunking strategy.
""")

    dispatcher = SmartDispatcher(
        semantic_kwargs={"embedding_model": "minishlab/potion-base-8M", "threshold": 0.3},
        hierarchical_kwargs={"parent_size": 400, "child_size": 150},
    )
    all_chunks = dispatcher.chunk(sample_docs)

    print(f"\n  Total chunks: {len(all_chunks)}")
    print(f"\n  {'File':<35} {'Strategy':<20} {'folder_path':<25} Chunk#")
    print(f"  {sep}")
    for c in all_chunks:
        fname = c.metadata.get("file_name", "?")
        strategy = c.metadata.get("strategy", "?")
        folder = c.metadata.get("folder_path", "?")
        print(f"  {fname:<35} {strategy:<20} {folder:<25} [{c.chunk_index}]")

    print(f"""
  KEY INSIGHT:
  - Folder hierarchy ("HR/Policies", "Engineering/Runbooks") → chunk METADATA
  - File type (.md, .pdf, .txt) → chunking STRATEGY selection
  - At query time: filter by folder_depth_1="HR" to scope search to HR docs
    without changing how text was split.
""")


if __name__ == "__main__":
    main()
