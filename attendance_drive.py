"""Attendance photo upload to Google Drive.

Reuses the OAuth-refresh + multipart-upload plumbing from archive.py, but
targets a separate folder (GDRIVE_ATTENDANCE_FOLDER_ID) so clock-in/out selfies
land beside — not inside — the monthly data archive. Only the returned Drive
file id + the robust human name are persisted on attendance_test; no image
bytes touch Postgres.
"""

from __future__ import annotations

import base64
import os
import re
from typing import Optional, Tuple

from archive import _drive_access_token, _drive_upload, ArchiveError


class AttendanceUploadError(Exception):
    pass


def drive_configured() -> bool:
    return all(os.getenv(k) for k in (
        "GDRIVE_CLIENT_ID", "GDRIVE_CLIENT_SECRET",
        "GDRIVE_REFRESH_TOKEN", "GDRIVE_ATTENDANCE_FOLDER_ID",
    ))


def _sanitize(part: str) -> str:
    """Filesystem/Drive-safe token: spaces→_, drop anything but alnum/_/-."""
    s = re.sub(r"\s+", "_", (part or "").strip())
    s = re.sub(r"[^A-Za-z0-9_-]", "", s)
    return s or "unknown"


def photo_name(location: str, ist_date: str, employee: str, event: str) -> str:
    """<Location>_<YYYY-MM-DD>_<Employee>_<in|out>.jpg — robust, collision-safe."""
    return f"{_sanitize(location)}_{_sanitize(ist_date)}_{_sanitize(employee)}_{_sanitize(event)}.jpg"


def upload_photo(photo_b64: str, name: str) -> str:
    """Upload a base64 JPEG to the attendance Drive folder. Returns file id.
    Raises AttendanceUploadError if Drive isn't configured or the upload fails."""
    if not drive_configured():
        raise AttendanceUploadError("Drive not configured (set GDRIVE_ATTENDANCE_FOLDER_ID + OAuth creds)")
    raw = photo_b64.split(",", 1)[-1] if photo_b64 else ""   # tolerate data: URLs
    try:
        blob = base64.b64decode(raw)
    except Exception as e:
        raise AttendanceUploadError(f"Bad base64 image: {e}")
    if not blob:
        raise AttendanceUploadError("Empty image")
    creds = {
        "GDRIVE_CLIENT_ID": os.getenv("GDRIVE_CLIENT_ID"),
        "GDRIVE_CLIENT_SECRET": os.getenv("GDRIVE_CLIENT_SECRET"),
        "GDRIVE_REFRESH_TOKEN": os.getenv("GDRIVE_REFRESH_TOKEN"),
    }
    folder = os.getenv("GDRIVE_ATTENDANCE_FOLDER_ID")
    try:
        access = _drive_access_token(creds)
        meta = _drive_upload(access, folder, name, blob, "image/jpeg")
    except ArchiveError as e:
        raise AttendanceUploadError(str(e))
    return meta.get("id", "")
