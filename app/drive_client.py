"""Read-only Google Drive API v3 client using Service Account credentials."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from app.config import settings

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
FOLDER_MIME = "application/vnd.google-apps.folder"
SHEET_MIME = "application/vnd.google-apps.spreadsheet"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class DriveClient:
    def __init__(self, credentials_file: Path | None = None):
        self.credentials_file = Path(credentials_file or settings.gdrive_credentials_file)
        self._creds: service_account.Credentials | None = None
        self._cached_service = None

    def get_credentials(self) -> service_account.Credentials:
        if self._creds is None:
            if not self.credentials_file.exists():
                raise FileNotFoundError(
                    f"Google Drive service account file not found: {self.credentials_file}"
                )
            self._creds = service_account.Credentials.from_service_account_file(
                str(self.credentials_file), scopes=SCOPES
            )
        if not self._creds.valid:
            self._creds.refresh(GoogleAuthRequest())
        return self._creds

    def get_access_token(self) -> str:
        creds = self.get_credentials()
        if not creds.token or creds.expired:
            creds.refresh(GoogleAuthRequest())
        return creds.token

    def _service(self):
        if self._cached_service is None:
            self._cached_service = build(
                "drive", "v3", credentials=self.get_credentials(), cache_discovery=False
            )
        return self._cached_service

    def list_children(self, folder_id: str) -> list[dict[str, Any]]:
        service = self._service()
        items: list[dict[str, Any]] = []
        page_token = None
        while True:
            resp = (
                service.files()
                .list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields=(
                        "nextPageToken, files(id, name, mimeType, size, "
                        "modifiedTime, createdTime, parents)"
                    ),
                    pageSize=1000,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                    pageToken=page_token,
                )
                .execute()
            )
            items.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items

    def walk_folder(self, folder_id: str, path: str = "") -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for item in self.list_children(folder_id):
            item_path = f"{path}/{item['name']}" if path else item["name"]
            entry = {
                "id": item["id"],
                "name": item["name"],
                "path": item_path,
                "parent_path": path or "/",
                "mimeType": item["mimeType"],
                "size": int(item.get("size", 0)),
                "modifiedTime": item.get("modifiedTime"),
                "createdTime": item.get("createdTime"),
            }
            results.append(entry)
            if item["mimeType"] == FOLDER_MIME:
                results.extend(self.walk_folder(item["id"], item_path))
        return results

    def get_file_metadata(self, file_id: str) -> dict[str, Any]:
        service = self._service()
        return (
            service.files()
            .get(
                fileId=file_id,
                fields="id, name, mimeType, size, modifiedTime",
                supportsAllDrives=True,
            )
            .execute()
        )

    def download_bytes(self, file_id: str, export_mime: str | None = None) -> bytes:
        service = self._service()
        if export_mime:
            request = service.files().export_media(fileId=file_id, mimeType=export_mime)
        else:
            request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()
