"""Sources d'actualité : dossier Google Drive de l'utilisateur et recherche web (Serper)."""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass

import requests

from .config import get_settings

log = logging.getLogger(__name__)

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
MAX_DOC_CHARS = 6000
MAX_DOCS = 15


@dataclass
class SourceItem:
    title: str
    content: str
    url: str = ""
    origin: str = "web"  # web | drive


class SourceError(RuntimeError):
    pass


# --- Google Drive --------------------------------------------------------------

def _drive_service():
    path = get_settings().google_service_account_file
    if not path:
        raise SourceError("Google Drive non configuré sur l'instance (GOOGLE_SERVICE_ACCOUNT_FILE).")
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(path, scopes=DRIVE_SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def service_account_email() -> str:
    path = get_settings().google_service_account_file
    if not path:
        return ""
    import json

    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("client_email", "")
    except OSError:
        return ""


def _extract_text(service, f: dict) -> str:
    mime = f["mimeType"]
    if mime == "application/vnd.google-apps.document":
        data = service.files().export(fileId=f["id"], mimeType="text/plain").execute()
        return data.decode("utf-8", "ignore")
    if mime in ("text/plain", "text/markdown", "text/csv", "text/html"):
        return service.files().get_media(fileId=f["id"]).execute().decode("utf-8", "ignore")
    if mime == "application/pdf":
        from pypdf import PdfReader

        raw = service.files().get_media(fileId=f["id"]).execute()
        reader = PdfReader(io.BytesIO(raw))
        return "\n".join((page.extract_text() or "") for page in reader.pages[:20])
    return ""


def read_drive_folder(folder_id: str) -> list[SourceItem]:
    """Lit les documents récents du dossier partagé avec le compte de service."""
    service = _drive_service()
    files = (
        service.files()
        .list(
            q=f"'{folder_id}' in parents and trashed = false",
            orderBy="modifiedTime desc",
            pageSize=MAX_DOCS,
            fields="files(id,name,mimeType,webViewLink,modifiedTime)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
        .get("files", [])
    )
    items = []
    for f in files:
        try:
            text = _extract_text(service, f).strip()
        except Exception:  # noqa: BLE001
            log.warning("Lecture impossible du fichier Drive %s", f.get("name"), exc_info=True)
            continue
        if text:
            items.append(SourceItem(f["name"], text[:MAX_DOC_CHARS], f.get("webViewLink", ""), "drive"))
    return items


def export_to_drive(folder_id: str, name: str, html: str) -> str:
    """Dépose le brouillon HTML dans le dossier Drive (converti en Google Doc)."""
    from googleapiclient.http import MediaIoBaseUpload

    service = _drive_service()
    media = MediaIoBaseUpload(io.BytesIO(html.encode("utf-8")), mimetype="text/html")
    created = (
        service.files()
        .create(
            body={"name": name, "parents": [folder_id], "mimeType": "application/vnd.google-apps.document"},
            media_body=media,
            fields="id,webViewLink",
            supportsAllDrives=True,
        )
        .execute()
    )
    return created.get("webViewLink", "")


# --- Recherche web -------------------------------------------------------------

def search_web(topic: str, num: int = 8) -> list[SourceItem]:
    key = get_settings().serper_api_key
    if not key:
        return []
    resp = requests.post(
        "https://google.serper.dev/news",
        headers={"X-API-KEY": key, "Content-Type": "application/json"},
        json={"q": topic, "num": num, "tbs": "qdr:w"},
        timeout=20,
    )
    resp.raise_for_status()
    return [
        SourceItem(n.get("title", ""), f"{n.get('source', '')} — {n.get('date', '')}\n{n.get('snippet', '')}",
                   n.get("link", ""), "web")
        for n in resp.json().get("news", [])
    ]
