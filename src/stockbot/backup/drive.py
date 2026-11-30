"""Minimal Google Drive v3 client over httpx (no Google SDK).

Auth: OAuth refresh token for the owner's personal account (service accounts have no Drive storage
quota on personal accounts). Scope `drive.file` only: the bot sees just the files it created itself.
"""
from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
API = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
SCOPE = "https://www.googleapis.com/auth/drive.file"
FOLDER_MIME = "application/vnd.google-apps.folder"
CHUNK = 8 * 1024 * 1024  # must be a multiple of 256 KiB


def auth_url(client_id: str, redirect_uri: str, state: str = "") -> str:
    return AUTH_URL + "?" + urlencode({"client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
                                       "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": state})


def exchange_code(client_id: str, client_secret: str, code: str, redirect_uri: str,
                  client: httpx.Client | None = None) -> str:
    http = client or httpx.Client(timeout=30)
    r = http.post(TOKEN_URL, data={"code": code, "client_id": client_id, "client_secret": client_secret,
                                   "redirect_uri": redirect_uri, "grant_type": "authorization_code"})
    r.raise_for_status()
    token = r.json().get("refresh_token")
    if not token:
        raise RuntimeError("refresh token을 받지 못했습니다. 구글 계정 권한에서 이 앱을 지우고 다시 시도하세요.")
    return token


def _q(s: str) -> str:
    return s.replace("\\", "\\\\").replace("'", "\\'")


class DriveClient:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str, client: httpx.Client | None = None,
                 chunk_size: int = CHUNK):
        self._cid, self._secret, self._refresh = client_id, client_secret, refresh_token
        self._http = client or httpx.Client(timeout=120)
        self._chunk = chunk_size
        self._token: str | None = None
        self._exp = 0.0

    def _auth(self) -> dict[str, str]:
        if not self._token or time.time() > self._exp - 60:
            r = self._http.post(TOKEN_URL, data={"client_id": self._cid, "client_secret": self._secret,
                                                 "refresh_token": self._refresh, "grant_type": "refresh_token"})
            if r.status_code >= 400:
                raise RuntimeError(f"구글 인증 실패 ({r.status_code}). refresh token이 만료됐을 수 있습니다: {r.text[:200]}")
            data = r.json()
            self._token, self._exp = data["access_token"], time.time() + float(data.get("expires_in", 3600))
        return {"Authorization": f"Bearer {self._token}"}

    def ensure_folder(self, name: str) -> str:
        q = f"name = '{_q(name)}' and mimeType = '{FOLDER_MIME}' and trashed = false"
        r = self._http.get(API, params={"q": q, "fields": "files(id,name)", "pageSize": 10}, headers=self._auth())
        r.raise_for_status()
        files = r.json().get("files", [])
        if files:
            return files[0]["id"]
        r = self._http.post(API, json={"name": name, "mimeType": FOLDER_MIME}, headers=self._auth())
        r.raise_for_status()
        return r.json()["id"]

    def upload(self, path: Path, name: str, folder_id: str, mime: str = "application/gzip") -> dict:
        total = path.stat().st_size
        r = self._http.post(UPLOAD, params={"uploadType": "resumable"}, json={"name": name, "parents": [folder_id]},
                            headers={**self._auth(), "X-Upload-Content-Type": mime,
                                     "X-Upload-Content-Length": str(total)})
        r.raise_for_status()
        session = r.headers["Location"]
        offset = 0
        budget = 3 * (total // self._chunk + 1) + 5  # never loop forever if Drive keeps rejecting chunks
        with open(path, "rb") as f:
            while True:
                budget -= 1
                if budget < 0:
                    raise RuntimeError("드라이브 업로드가 진행되지 않습니다 (재시도 한도 초과).")
                f.seek(offset)
                data = f.read(self._chunk)
                end = offset + len(data) - 1
                r = self._http.put(session, content=data,
                                   headers={**self._auth(), "Content-Range": f"bytes {offset}-{end}/{total}"})
                if r.status_code in (200, 201):
                    return r.json()
                if r.status_code != 308:
                    raise RuntimeError(f"드라이브 업로드 실패 ({r.status_code}): {r.text[:200]}")
                got = r.headers.get("Range")  # e.g. "bytes=0-262143": resume from what Drive actually stored
                offset = int(got.split("-")[1]) + 1 if got else 0

    def list(self, folder_id: str, prefix: str) -> list[dict]:
        q = f"'{_q(folder_id)}' in parents and name contains '{_q(prefix)}' and trashed = false"
        r = self._http.get(API, params={"q": q, "fields": "files(id,name,size,createdTime)", "pageSize": 1000,
                                        "orderBy": "createdTime"}, headers=self._auth())
        r.raise_for_status()
        return [f for f in r.json().get("files", []) if f["name"].startswith(prefix)]

    def delete(self, file_id: str) -> None:
        r = self._http.delete(f"{API}/{file_id}", headers=self._auth())
        if r.status_code not in (200, 204, 404):
            r.raise_for_status()
