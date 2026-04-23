"""
Confluence Extractor
--------------------
Pulls pages from a Confluence space using the REST API.
Requires: atlassian-python-api, beautifulsoup4

Setup:
  CONFLUENCE_URL=https://your-org.atlassian.net
  CONFLUENCE_USER=you@example.com
  CONFLUENCE_TOKEN=<API token from id.atlassian.com>
"""

import os
from abc import ABC, abstractmethod
from bs4 import BeautifulSoup
from atlassian import Confluence
from shared.models import Document


class BaseExtractor(ABC):
    @abstractmethod
    def extract(self, source) -> list[Document]: ...


class ConfluenceExtractor(BaseExtractor):
    """
    Extracts all pages from a Confluence space as Documents.

    Each page becomes one Document. The storage-format HTML body is
    stripped to plain text so downstream chunkers work on clean prose.

    Args:
        space_key: Confluence space key, e.g. "MYPROJ" or "~username"
        limit: max pages to fetch per API call (default 50)
    """

    def __init__(self, space_key: str, limit: int = 50):
        self.space_key = space_key
        self.limit = limit
        self.client = Confluence(
            url=os.environ["CONFLUENCE_URL"],
            username=os.environ["CONFLUENCE_USER"],
            password=os.environ["CONFLUENCE_TOKEN"],  # API token acts as password
            cloud=True,
        )

    def extract(self, source=None) -> list[Document]:
        """
        source is ignored — the space_key passed at init drives extraction.
        Signature matches BaseExtractor for pipeline compatibility.
        """
        docs: list[Document] = []
        start = 0

        while True:
            results = self.client.get_all_pages_from_space(
                space=self.space_key,
                start=start,
                limit=self.limit,
                expand="body.storage,ancestors,version",
            )
            if not results:
                break

            for page in results:
                html_body = page["body"]["storage"]["value"]
                text = _html_to_text(html_body)
                if not text.strip():
                    continue

                ancestors = [a["title"] for a in page.get("ancestors", [])]
                docs.append(
                    Document(
                        content=text,
                        source=f"confluence://{self.space_key}/{page['id']}",
                        metadata={
                            "page_id": page["id"],
                            "title": page["title"],
                            "space": self.space_key,
                            "ancestors": ancestors,
                            "url": (
                                os.environ["CONFLUENCE_URL"]
                                + "/wiki"
                                + page["_links"]["webui"]
                            ),
                            "version": page["version"]["number"],
                        },
                    )
                )

            start += self.limit
            if len(results) < self.limit:
                break  # last page

        print(f"[ConfluenceExtractor] Fetched {len(docs)} pages from space '{self.space_key}'")
        return docs


def _html_to_text(html: str) -> str:
    """Strip HTML tags, collapse whitespace."""
    soup = BeautifulSoup(html, "html.parser")
    # Remove script/style noise
    for tag in soup(["script", "style", "ac:structured-macro"]):
        tag.decompose()
    lines = (line.strip() for line in soup.get_text(separator="\n").splitlines())
    return "\n".join(line for line in lines if line)
