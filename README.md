# RAG Chunking Strategies

A production-ready chunking pipeline for RAG (Retrieval-Augmented Generation) systems
that ingest content from **Confluence wikis** and **SharePoint document libraries**.

All source documents are normalised to **markdown** before chunking.
The pipeline then automatically selects the best chunking strategy per document
based on source type and the actual structure of the converted markdown.

---

## Table of Contents

- [Pipeline Overview](#pipeline-overview)
- [Chunking Strategy Decision Guide](#chunking-strategy-decision-guide)
- [Project Structure](#project-structure)
- [Setup](#setup)
- [Running the Demo](#running-the-demo)
- [Configuration](#configuration)
- [Source Extractors](#source-extractors)
- [Chunkers](#chunkers)
- [Enrichment](#enrichment)
- [Query-Time Retrieval](#query-time-retrieval)
- [Extending the Pipeline](#extending-the-pipeline)

---

## Pipeline Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                        DATA SOURCES                             │
│                                                                 │
│   Confluence Wiki          SharePoint Folder / Subfolders       │
│   (REST API)               (Microsoft Graph API)                │
└────────────┬───────────────────────────┬────────────────────────┘
             │                           │
             ▼                           ▼
┌─────────────────────────────────────────────────────────────────┐
│                     EXTRACTION LAYER                            │
│                                                                 │
│   ConfluenceExtractor          SharePointExtractor              │
│   • Page content               • .md / .docx / .pdf / .txt     │
│   • Ancestor breadcrumb        • Folder path (depth 1/2/3)      │
│   • Space, page ID, URL        • last_modified, web_url         │
└─────────────────────────┬───────────────────────────────────────┘
                          │  list[Document]
                          ▼
┌─────────────────────────────────────────────────────────────────┐
│                    MARKDOWN NORMALISATION                        │
│                                                                 │
│   (your existing converter — html2text, markdownify, etc.)      │
│   All document types → unified markdown text                    │
└─────────────────────────┬───────────────────────────────────────┘
                          │  list[Document]  (content = markdown)
                          ▼
┌─────────────────────────────────────────────────────────────────┐
│                   MARKDOWN ENRICHER                             │
│                                                                 │
│   Injects a provenance block at the top of each document        │
│   BEFORE chunking, so every chunk carries source context.       │
│                                                                 │
│   SharePoint example:          Confluence example:              │
│   ---                          ---                              │
│   source: HR > Policies >      source: Platform > Auth >        │
│           Leave_Policy                  Token Rotation          │
│   folder: HR/Policies          space: PLATFORM                  │
│   type: sharepoint             type: confluence                 │
│   ---                          ---                              │
└─────────────────────────┬───────────────────────────────────────┘
                          │  list[Document]  (enriched markdown)
                          ▼
┌─────────────────────────────────────────────────────────────────┐
│                   SMART DISPATCHER                              │
│                                                                 │
│   Selects chunking strategy per document (see Decision Guide)   │
│                                                                 │
│   ┌──────────────────┐  ┌──────────────┐  ┌─────────────────┐  │
│   │MarkdownHeader    │  │ Hierarchical │  │   Semantic      │  │
│   │Chunker           │  │ Chunker      │  │   Chunker       │  │
│   │(chonkie)         │  │ (chonkie)    │  │   (chonkie)     │  │
│   └──────────────────┘  └──────────────┘  └─────────────────┘  │
└─────────────────────────┬───────────────────────────────────────┘
                          │  list[Chunk]  (with metadata)
                          ▼
┌─────────────────────────────────────────────────────────────────┐
│                 EMBED  →  INDEX  →  RETRIEVE                    │
│                                                                 │
│   Embed chunks  →  Vector store (ChromaDB / pgvector)           │
│   Query router  →  Auto-scope filter + source deduplication     │
└─────────────────────────────────────────────────────────────────┘
```

---

## Chunking Strategy Decision Guide

This is the core decision logic applied by `SmartDispatcher` to every document.

```
Document arrives (converted to markdown)
│
├── Source starts with confluence://
│   └──▶ MARKDOWN HEADER  (Confluence always has reliable headings)
│
├── File extension is .md / .html / .htm
│   └──▶ MARKDOWN HEADER  (markdown files are always heading-structured)
│
├── File extension is .txt
│   └──▶ SEMANTIC  (plain text has no formatting cues)
│
└── File extension is .docx / .pdf / unknown
    │
    └── Run header density check on converted markdown
        │
        │  density = (lines starting with #) / (total lines)
        │
        ├── .docx — density ≥ 0.02?
        │   ├── YES  →  MARKDOWN HEADER  (author used Word Heading styles)
        │   └── NO   →  HIERARCHICAL     (author used bold/font-size as fake headings)
        │
        ├── .pdf  — density ≥ 0.03?
        │   ├── YES  →  MARKDOWN HEADER  (digital PDF with preserved structure)
        │   └── NO   →  SEMANTIC         (scanned / OCR / multi-column PDF)
        │
        └── unknown — density ≥ 0.02?
            ├── YES  →  MARKDOWN HEADER
            └── NO   →  HIERARCHICAL     (safe fallback)
```

### Why the density check matters

When converting `.docx` → markdown, whether headings survive depends on how authors
wrote their documents:

| Author behaviour | Converter output | Strategy chosen |
|---|---|---|
| Used Word **Heading 1/2/3 styles** | `# Title`, `## Section` | Markdown Header ✅ |
| Used **bold + large font** as fake heading | `**Title**`, plain text | Hierarchical ✅ |
| Mixed both | Partial headings | Density check picks the safer option |

Same for PDFs: digital PDFs sometimes preserve structure; scanned/OCR output is always
flat prose. The density check detects this automatically at runtime.

### Strategy comparison

| Strategy | How it splits | Best for | Produces |
|---|---|---|---|
| **Markdown Header** | At `#` / `##` / `###` heading boundaries | Confluence pages, well-authored `.md`, `.docx` with proper Heading styles | Chunks aligned to human sections; `section_path` breadcrumb in metadata |
| **Hierarchical** | Two passes: large parent (1500 chars) → small child (300 chars) | Long `.docx` with no headings, policy docs, legal contracts | Small child chunks indexed for precision; large parent chunks returned to LLM for context |
| **Semantic** | At topic-shift boundaries detected by sentence embeddings | Flat PDFs, OCR output, `.txt`, unstructured prose | Variable-size chunks aligned to natural topic changes |

---

## Project Structure

```
chunking/
│
├── shared/
│   └── models.py                  # Document, Chunk, EmbeddedChunk dataclasses
│
├── extractors/
│   ├── confluence_extractor.py    # Pulls pages from Confluence REST API
│   ├── sharepoint_extractor.py    # Pulls files from SharePoint via Graph API
│   └── markdown_enricher.py       # Injects provenance block before chunking
│
├── chunkers/
│   ├── markdown_header_chunker.py # Splits on H1/H2/H3 headings
│   ├── semantic_chunker.py        # Splits at topic-shift boundaries (embeddings)
│   ├── hierarchical_chunker.py    # Parent-child two-level splitting
│   └── smart_dispatcher.py        # Auto-selects strategy via density check
│
├── retrieval/
│   └── query_router.py            # Scope filtering + overlap deduplication
│
├── demo.py                        # Side-by-side demo of all strategies
├── config.yaml                    # Tunable parameters
├── pyproject.toml                 # Dependencies (uv / hatchling)
└── uv.lock                        # Pinned dependency tree
```

---

## Setup

### Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) package manager

### Install

```bash
# Clone the repo
git clone <your-repo-url>
cd chunking

# Create virtual environment and install dependencies
uv venv
uv pip install -e ".[dev]"

# Activate the environment
source .venv/bin/activate    # macOS / Linux
.venv\Scripts\activate       # Windows
```

### Credentials (for real sources)

Create a `.env` file (never commit this):

```bash
# Confluence
CONFLUENCE_URL=https://your-org.atlassian.net
CONFLUENCE_USER=you@example.com
CONFLUENCE_TOKEN=<API token from id.atlassian.com>
CONFLUENCE_SPACE=MYSPACE

# SharePoint (Azure App Registration)
SHAREPOINT_TENANT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
SHAREPOINT_CLIENT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
SHAREPOINT_CLIENT_SECRET=your-client-secret
SHAREPOINT_DRIVE_ID=your-drive-id
SHAREPOINT_FOLDER=/General/Docs          # optional, defaults to root
```

---

## Running the Demo

All demos use a built-in sample document by default (no credentials needed).

```bash
# Run all strategy demos
python demo.py

# Run a specific strategy
python demo.py --strategy markdown
python demo.py --strategy semantic
python demo.py --strategy hierarchical
python demo.py --strategy dispatcher      # SmartDispatcher with mixed file types
python demo.py --strategy enrichment      # Enrichment + query routing end-to-end

# Run against real Confluence space
python demo.py --source confluence

# Run against real SharePoint folder
python demo.py --source sharepoint
```

---

## Configuration

Edit `config.yaml` to tune chunker parameters without touching code:

```yaml
chunking:
  # Markdown Header Chunker
  markdown_header:
    max_chunk_size: 1500      # cap sections longer than this (chars)
    chunk_overlap: 100

  # Semantic Chunker
  semantic:
    embedding_model: "minishlab/potion-base-8M"   # fast CPU model (model2vec)
    threshold: 0.5            # 0=more splits, 1=fewer splits
    chunk_size: 512

  # Hierarchical Chunker
  hierarchical:
    parent_size: 1500         # large context chunk (chars)
    child_size: 300           # small indexed chunk (chars)

  # Header density thresholds (SmartDispatcher)
  # Increase to require more headings before trusting markdown_header strategy
  density_thresholds:
    md:   0.01
    html: 0.01
    docx: 0.02
    pdf:  0.03
```

---

## Source Extractors

### ConfluenceExtractor

Fetches all pages from a Confluence space via the REST API.

```python
from extractors.confluence_extractor import ConfluenceExtractor

extractor = ConfluenceExtractor(space_key="PLATFORM")
docs = extractor.extract()
# Each Document carries: page_id, title, space, ancestors, url, version
```

### SharePointExtractor

Fetches files from a SharePoint document library folder via Microsoft Graph API.
Supported formats: `.md`, `.txt`, `.docx`, `.pdf`, `.html`.

```python
from extractors.sharepoint_extractor import SharePointExtractor

extractor = SharePointExtractor(
    drive_id="your-drive-id",
    folder_path="/HR/Policies",
    recursive=True,            # descend into subfolders
)
docs = extractor.extract()
# Each Document carries: file_name, file_ext, folder_path,
#                        folder_depth_1/2/3, last_modified, web_url
```

---

## Chunkers

### MarkdownHeaderChunker

```python
from chunkers.markdown_header_chunker import MarkdownHeaderChunker

chunker = MarkdownHeaderChunker(max_chunk_size=1500, chunk_overlap=100)
chunks = chunker.chunk(docs)
# Chunk metadata: header_1, header_2, header_3, section_path
```

### SemanticSimilarityChunker

```python
from chunkers.semantic_chunker import SemanticSimilarityChunker

chunker = SemanticSimilarityChunker(
    embedding_model="minishlab/potion-base-8M",  # CPU-friendly
    threshold=0.5,
)
chunks = chunker.chunk(docs)
```

### HierarchicalChunker

```python
from chunkers.hierarchical_chunker import HierarchicalChunker, ParentStore

store = ParentStore()   # share this with your retriever
chunker = HierarchicalChunker(parent_size=1500, child_size=300, store=store)
child_chunks = chunker.chunk(docs)   # index these in your vector store

# At query time — hydrate children to parents for LLM context
parent = chunker.get_parent(child_chunks[0].parent_id)
```

### SmartDispatcher (recommended for production)

```python
from chunkers.smart_dispatcher import SmartDispatcher

dispatcher = SmartDispatcher(
    markdown_header_kwargs={"max_chunk_size": 1500},
    semantic_kwargs={"embedding_model": "minishlab/potion-base-8M"},
    hierarchical_kwargs={"parent_size": 1500, "child_size": 300},
    overrides={"pdf": "semantic"},   # optional: force a strategy for an ext
)
chunks = dispatcher.chunk(docs)
# Each chunk has: strategy, strategy_reason in metadata
```

---

## Enrichment

Always run `MarkdownEnricher` **after extraction and before chunking**.
It bakes the folder/space/ancestor context into the markdown text so
chunks carry provenance even when metadata filtering is not applied.

```python
from extractors.markdown_enricher import MarkdownEnricher

enricher = MarkdownEnricher(include_in_content=True)
enriched_docs = enricher.enrich(docs)
# Each doc now starts with a --- provenance block ---
# Each doc metadata gains: provenance_type, provenance_label
```

**Full pipeline sequence:**

```python
docs = extractor.extract()
enriched = enricher.enrich(docs)     # ← do not skip this step
chunks = dispatcher.chunk(enriched)
```

---

## Query-Time Retrieval

### Scope filtering

```python
from retrieval.query_router import ScopeFilter, classify_query, deduplicate_by_source

sf = ScopeFilter()

# Explicit scope — user selects a folder
filters = sf.for_sharepoint_folder("HR")
results = vector_store.search(query_embedding, top_k=10, filters=filters)

# Auto-classify — infer scope from query keywords
filters = classify_query("what is the leave policy?")
# → {"folder_depth_1": "HR"}

# Full retrieval pipeline
results = retrieve(
    query="what is the token rotation policy?",
    query_embedding=embed(query),
    vector_store=vector_store,
    top_k=10,
    auto_classify=True,
    dedup_per_source=2,     # max 2 chunks from same source file
)
```

### Overlap deduplication (Confluence overlap problem)

When the same topic exists in multiple Confluence spaces or SharePoint folders,
`deduplicate_by_source()` prevents one verbose document from flooding results:

```python
results = deduplicate_by_source(results, max_per_source=2)
```

---

## Extending the Pipeline

### Add a new file type

1. Add parsing logic to `extractors/sharepoint_extractor.py` → `_parse_file()`.
2. Add the extension to `HEADER_DENSITY_THRESHOLDS` and `LOW_DENSITY_FALLBACK`
   in `chunkers/smart_dispatcher.py`.

### Add a new data source

1. Create `extractors/your_source_extractor.py` implementing `BaseExtractor`.
2. Ensure each `Document` has `source`, `file_ext`, and relevant folder/hierarchy
   metadata so `MarkdownEnricher` and `SmartDispatcher` can work without changes.

### Tune strategy selection

Adjust `HEADER_DENSITY_THRESHOLDS` in `smart_dispatcher.py`:

```python
# Require richer headings before trusting markdown_header for Word docs
HEADER_DENSITY_THRESHOLDS["docx"] = 0.05
```

Or force a strategy for a specific extension at runtime:

```python
dispatcher = SmartDispatcher(overrides={"docx": "hierarchical"})
```

### Add a new chunking strategy

1. Create `chunkers/your_chunker.py` implementing `BaseChunker.chunk()`.
2. Register it in `SmartDispatcher._get_chunker()`.
3. Add it to `LOW_DENSITY_FALLBACK` if it should be a density-check fallback.
