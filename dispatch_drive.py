"""Dispatch photo upload to Google Drive.

Mirrors attendance_drive.py but targets its OWN folder (GDRIVE_DISPATCH_FOLDER_ID,
set in Render) so IM dispatch-proof photos land in an `inventory_dispatches`
folder, separate from attendance selfies and the data archive. Only the returned
Drive file id + name are persisted on procurements_test; no image bytes touch
Postgres.

Naming (per client request): <cim_name>_<to_location>.png — the dispatching
inventory manager and the destination cart. Drive keeps same-named files as
distinct objects, so repeat dispatches don't overwrite each other.
"""

from __future__ import annotations

import base64
import os
import re

from archive import _drive_access_token, _drive_upload, ArchiveError


class DispatchUploadError(Exception):
    pass


def drive_configured() -> bool:
    return all(os.getenv(k) for k in (
        "GDRIVE_CLIENT_ID", "GDRIVE_CLIENT_SECRET",
        "GDRIVE_REFRESH_TOKEN", "GDRIVE_DISPATCH_FOLDER_ID",
    ))


def _sanitize(part: str) -> str:
    """Drive-safe token: spaces→_, drop anything but alnum/_/-."""
    s = re.sub(r"\s+", "_", (part or "").strip())
    s = re.sub(r"[^A-Za-z0-9_-]", "", s)
    return s or "unknown"


def photo_name(cim_name: str, to_location: str, pr_id=None) -> str:
    """<cim_name>_<to_location>[_PR<id>].png — pr_id keeps repeat dispatches distinct."""
    base = f"{_sanitize(cim_name)}_{_sanitize(to_location)}"
    if pr_id is not None:
        base += f"_PR{_sanitize(str(pr_id))}"
    return f"{base}.png"


def upload_photo(photo_b64: str, name: str) -> str:
    """Upload a base64 image to the dispatch Drive folder. Returns the file id.
    Raises DispatchUploadError if Drive isn't configured or the upload fails."""
    if not drive_configured():
        raise DispatchUploadError("Drive not configured (set GDRIVE_DISPATCH_FOLDER_ID + OAuth creds)")
    raw = photo_b64.split(",", 1)[-1] if photo_b64 else ""   # tolerate data: URLs
    try:
        blob = base64.b64decode(raw)
    except Exception as e:
        raise DispatchUploadError(f"Bad base64 image: {e}")
    if not blob:
        raise DispatchUploadError("Empty image")
    creds = {
        "GDRIVE_CLIENT_ID": os.getenv("GDRIVE_CLIENT_ID"),
        "GDRIVE_CLIENT_SECRET": os.getenv("GDRIVE_CLIENT_SECRET"),
        "GDRIVE_REFRESH_TOKEN": os.getenv("GDRIVE_REFRESH_TOKEN"),
    }
    folder = os.getenv("GDRIVE_DISPATCH_FOLDER_ID")
    try:
        access = _drive_access_token(creds)
        meta = _drive_upload(access, folder, name, blob, "image/png")
    except ArchiveError as e:
        raise DispatchUploadError(str(e))
    return meta.get("id", "")
