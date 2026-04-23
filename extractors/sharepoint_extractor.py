"""
SharePoint Extractor
--------------------
Downloads files from a SharePoint document library folder via Microsoft Graph API.
Requires: requests, pdfplumber, python-docx, beautifulsoup4

Setup (Azure App Registration):
  SHAREPOINT_TENANT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
  SHAREPOINT_CLIENT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
  SHAREPOINT_CLIENT_SECRET=your-client-secret
  SHAREPOINT_SITE_ID=your-site-id   # from Graph: /sites?search=<site-name>
"""

import io
import os
import requests
from abc import ABC, abstractmethod
from shared.models import Document


class BaseExtractor(ABC):
    @abstractmethod
    def extract(self, source) -> list[Document]: ...


class SharePointExtractor(BaseExtractor):
    """
    Extracts documents from a SharePoint folder using Microsoft Graph API.

    Supported file types: .txt, .md, .pdf, .docx, .html

    Args:
        drive_id:   SharePoint drive (document library) ID
        folder_path: relative path within the drive, e.g. "/General/Docs"
        recursive:  also descend into sub-folders (default True)
    """

    GRAPH_BASE = "https://graph.microsoft.com/v1.0"

    def __init__(self, drive_id: str, folder_path: str = "/", recursive: bool = True):
        self.drive_id = drive_id
        self.folder_path = folder_path.rstrip("/")
        self.recursive = recursive
        self._token: str | None = None

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def extract(self, source=None) -> list[Document]:
        self._token = _get_graph_token()
        items = self._list_items(self.folder_path)
        docs: list[Document] = []
        for item in items:
            docs.extend(self._process_item(item))
        print(f"[SharePointExtractor] Extracted {len(docs)} documents from '{self.folder_path}'")
        return docs

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _list_items(self, path: str) -> list[dict]:
        url = (
            f"{self.GRAPH_BASE}/drives/{self.drive_id}"
            f"/root:{path}:/children"
            if path and path != "/"
            else f"{self.GRAPH_BASE}/drives/{self.drive_id}/root/children"
        )
        items, next_link = [], url
        while next_link:
            resp = requests.get(next_link, headers=self._headers(), timeout=30)
            resp.raise_for_status()
            data = resp.json()
            items.extend(data.get("value", []))
            next_link = data.get("@odata.nextLink")
        return items

    def _process_item(self, item: dict, folder_trail: list[str] | None = None) -> list[Document]:
        """
        Recurse into folders, carrying a folder_trail list so every Document
        knows its full path ancestry: ["HR", "Policies", "Leave"].
        This trail is stored as metadata — it is NOT used for chunking directly,
        but it lets you filter search results by folder at query time.
        """
        folder_trail = folder_trail or []

        if "folder" in item:
            if not self.recursive:
                return []
            sub_path = item["parentReference"]["path"].split("root:")[1] + "/" + item["name"]
            sub_items = self._list_items(sub_path)
            docs = []
            # Extend the trail as we descend into this subfolder
            child_trail = folder_trail + [item["name"]]
            for sub in sub_items:
                docs.extend(self._process_item(sub, folder_trail=child_trail))
            return docs

        name: str = item["name"]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in {"txt", "md", "pdf", "docx", "html", "htm"}:
            return []

        download_url = item.get("@microsoft.graph.downloadUrl") or self._get_download_url(item["id"])
        raw = requests.get(download_url, timeout=60).content

        text = _parse_file(raw, ext, name)
        if not text.strip():
            return []

        # Build the full folder path string, e.g. "HR/Policies/Leave"
        folder_path = "/".join(folder_trail) if folder_trail else "/"

        return [
            Document(
                content=text,
                source=f"sharepoint://{self.drive_id}/{folder_path}/{name}",
                metadata={
                    "file_name": name,
                    "file_ext": ext,
                    "item_id": item["id"],
                    "size_bytes": item.get("size", 0),
                    "last_modified": item.get("lastModifiedDateTime", ""),
                    "web_url": item.get("webUrl", ""),
                    # ---- Folder hierarchy metadata ----
                    # Use these for query-time filtering, e.g.:
                    #   vector_store.search(q, filters={"folder_depth_1": "HR"})
                    "folder_path": folder_path,
                    "folder_depth_1": folder_trail[0] if len(folder_trail) > 0 else "",
                    "folder_depth_2": folder_trail[1] if len(folder_trail) > 1 else "",
                    "folder_depth_3": folder_trail[2] if len(folder_trail) > 2 else "",
                    "folder_trail": folder_trail,   # full list for custom logic
                },
            )
        ]

    def _get_download_url(self, item_id: str) -> str:
        url = f"{self.GRAPH_BASE}/drives/{self.drive_id}/items/{item_id}/content"
        resp = requests.get(url, headers=self._headers(), allow_redirects=False, timeout=10)
        return resp.headers["Location"]

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}


# ------------------------------------------------------------------
# Auth + file parsing helpers
# ------------------------------------------------------------------

def _get_graph_token() -> str:
    tenant = os.environ["SHAREPOINT_TENANT_ID"]
    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    resp = requests.post(url, data={
        "grant_type": "client_credentials",
        "client_id": os.environ["SHAREPOINT_CLIENT_ID"],
        "client_secret": os.environ["SHAREPOINT_CLIENT_SECRET"],
        "scope": "https://graph.microsoft.com/.default",
    }, timeout=15)
    resp.raise_for_status()
    return resp.json()["access_token"]


def _parse_file(raw: bytes, ext: str, name: str) -> str:
    if ext in {"txt", "md"}:
        return raw.decode("utf-8", errors="replace")

    if ext == "pdf":
        import pdfplumber
        pages = []
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            for page in pdf.pages:
                text = page.extract_text() or ""
                if text.strip():
                    pages.append(text)
        return "\n\n".join(pages)

    if ext == "docx":
        from docx import Document as DocxDocument
        doc = DocxDocument(io.BytesIO(raw))
        return "\n".join(p.text for p in doc.paragraphs if p.text.strip())

    if ext in {"html", "htm"}:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        return soup.get_text(separator="\n")

    return ""
