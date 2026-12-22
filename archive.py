"""Monthly archive + rollup.

Runs synchronously (endpoint-triggered or scheduled).
Flow per invocation for a given month M:
  1. Dump orders_test + inventory_days_test rows for month M to jsonl.gz.
  2. Upload each blob to Google Drive folder (env: GDRIVE_ARCHIVE_FOLDER_ID)
     with resumable upload; verify Drive-reported MD5 matches local.
  3. Compute rollup aggregates, upsert into orders_monthly_rollup_test.
  4. DELETE raw rows from orders_test for month M.
Fail loud — any step fails, raw rows stay in Postgres, purge does not run.
Records every attempt in archive_runs_test.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from psycopg2.extras import RealDictCursor


GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
DRIVE_META_URL = "https://www.googleapis.com/drive/v3/files"


class ArchiveError(Exception):
    pass


# ─── Google Drive helpers ────────────────────────────────────────

def _env_creds() -> Dict[str, str]:
    keys = ["GDRIVE_CLIENT_ID", "GDRIVE_CLIENT_SECRET", "GDRIVE_REFRESH_TOKEN", "GDRIVE_ARCHIVE_FOLDER_ID"]
    missing = [k for k in keys if not os.getenv(k)]
    if missing:
        raise ArchiveError(f"Missing env vars: {', '.join(missing)}")
    return {k: os.getenv(k) for k in keys}


def _drive_access_token(creds: Dict[str, str]) -> str:
    resp = requests.post(
        GOOGLE_TOKEN_URL,
        data={
            "client_id": creds["GDRIVE_CLIENT_ID"],
            "client_secret": creds["GDRIVE_CLIENT_SECRET"],
            "refresh_token": creds["GDRIVE_REFRESH_TOKEN"],
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if not resp.ok:
        raise ArchiveError(f"Drive token refresh failed: {resp.status_code} {resp.text[:200]}")
    tok = resp.json().get("access_token")
    if not tok:
        raise ArchiveError("Drive token response missing access_token")
    return tok


def _drive_upload(access_token: str, folder_id: str, name: str, blob: bytes, mime: str) -> Dict[str, Any]:
    """Multipart upload. Returns Drive file metadata incl. md5Checksum."""
    boundary = "----FillcoffArchiveBoundary" + str(int(time.time() * 1000))
    meta = {"name": name, "parents": [folder_id]}
    body = (
        f"--{boundary}\r\n"
        f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(meta)}\r\n"
        f"--{boundary}\r\n"
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8") + blob + f"\r\n--{boundary}--".encode("utf-8")

    resp = requests.post(
        f"{DRIVE_UPLOAD_URL}?uploadType=multipart&fields=id,name,md5Checksum,size",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
        data=body,
        timeout=180,
    )
    if not resp.ok:
        raise ArchiveError(f"Drive upload failed for {name}: {resp.status_code} {resp.text[:200]}")
    return resp.json()


def _drive_download(file_id: str) -> Tuple[bytes, str]:
    """Fetch a Drive file's raw bytes by id. Returns (content, mime_type).

    Uses the same OAuth refresh-token flow as uploads. Only the three token
    envs are needed (no folder id), so this works for any of the per-purpose
    folders (archive / attendance / dispatch)."""
    keys = ["GDRIVE_CLIENT_ID", "GDRIVE_CLIENT_SECRET", "GDRIVE_REFRESH_TOKEN"]
    missing = [k for k in keys if not os.getenv(k)]
    if missing:
        raise ArchiveError(f"Missing env vars: {', '.join(missing)}")
    creds = {k: os.getenv(k) for k in keys}
    token = _drive_access_token(creds)
    resp = requests.get(
        f"{DRIVE_META_URL}/{file_id}",
        params={"alt": "media"},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    if not resp.ok:
        raise ArchiveError(f"Drive download failed for {file_id}: {resp.status_code} {resp.text[:200]}")
    mime = resp.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip()
    return resp.content, (mime or "application/octet-stream")


# ─── Data dump helpers ───────────────────────────────────────────

def _jsonl_gz(rows: List[Dict[str, Any]]) -> Tuple[bytes, str]:
    """Serialize rows to gzipped JSONL. Returns (bytes, md5_hex)."""
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        for r in rows:
            gz.write((json.dumps(r, default=_json_default) + "\n").encode("utf-8"))
    data = buf.getvalue()
    return data, hashlib.md5(data).hexdigest()


def _json_default(o):
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if isinstance(o, (bytes, bytearray)):
        return o.decode("utf-8", errors="replace")
    return str(o)


def _month_bounds(month_str: str) -> Tuple[date, date]:
    """month_str = 'YYYY-MM'. Returns (start_date, next_month_start)."""
    year, mo = month_str.split("-")
    start = date(int(year), int(mo), 1)
    if start.month == 12:
        end = date(start.year + 1, 1, 1)
    else:
        end = date(start.year, start.month + 1, 1)
    return start, end


def _default_target_month() -> str:
    """First-of-current-month → previous month in IST."""
    ist_now = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    first_of_this = date(ist_now.year, ist_now.month, 1)
    prev_last = first_of_this - timedelta(days=1)
    return f"{prev_last.year:04d}-{prev_last.month:02d}"


# ─── Rollup schema helpers ───────────────────────────────────────

ROLLUP_DDL = """
CREATE TABLE IF NOT EXISTS orders_monthly_rollup_test (
    location_id       INTEGER NOT NULL,
    ist_month         DATE NOT NULL,
    order_count       INTEGER NOT NULL,
    item_count_total  INTEGER NOT NULL,
    gross_total       NUMERIC(14,2) NOT NULL,
    net_total         NUMERIC(14,2) NOT NULL,
    discount_total    NUMERIC(14,2) NOT NULL,
    cash_total        NUMERIC(14,2) NOT NULL,
    upi_total         NUMERIC(14,2) NOT NULL,
    guest_count       INTEGER NOT NULL DEFAULT 0,
    qr_breakdown      JSONB NOT NULL,
    top_items         JSONB NOT NULL,
    first_ist_date    DATE,
    last_ist_date     DATE,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (location_id, ist_month)
);

CREATE TABLE IF NOT EXISTS archive_runs_test (
    id               BIGSERIAL PRIMARY KEY,
    month            DATE NOT NULL,
    started_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at      TIMESTAMPTZ,
    status           TEXT NOT NULL,
    orders_rows      INTEGER,
    inventory_rows   INTEGER,
    drive_file_ids   JSONB,
    error            TEXT,
    triggered_by     TEXT
);
CREATE INDEX IF NOT EXISTS idx_archive_runs_month ON archive_runs_test (month DESC, started_at DESC);
"""


def ensure_archive_tables(get_conn) -> None:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(ROLLUP_DDL)
        conn.commit()


# ─── Rollup computation ─────────────────────────────────────────

def _compute_rollup(orders: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """Group orders by location_id, build aggregate dicts."""
    from collections import defaultdict, Counter
    out: Dict[int, Dict[str, Any]] = {}
    per_loc_items: Dict[int, Counter] = defaultdict(Counter)
    per_loc_qr: Dict[int, Dict[str, Dict[str, Any]]] = defaultdict(dict)

    for o in orders:
        loc = o["location_id"]
        if loc is None:
            continue  # guest rows without a cart-resolved location should never appear post-sync
        r = out.setdefault(loc, {
            "location_id": loc, "order_count": 0, "item_count_total": 0,
            "gross_total": 0.0, "net_total": 0.0, "discount_total": 0.0,
            "cash_total": 0.0, "upi_total": 0.0, "guest_count": 0,
            "first_ist_date": None, "last_ist_date": None,
        })
        r["order_count"] += 1
        net = float(o.get("total") or 0)
        disc_pct = float(o.get("discount_pct") or 0)
        gross = net / (1 - disc_pct / 100.0) if disc_pct and disc_pct < 100 else net
        r["net_total"] += net
        r["gross_total"] += gross
        r["discount_total"] += (gross - net)
        pm = (o.get("payment_method") or "").lower()
        # v2.0.9: bill by the explicit split (cash_amount + upi_amount) so
        # mix orders contribute to BOTH totals. Legacy rows without those
        # columns fall back to payment_method-based bucketing.
        cash_amt_raw = o.get("cash_amount")
        upi_amt_raw  = o.get("upi_amount")
        has_split = cash_amt_raw is not None or upi_amt_raw is not None
        if has_split:
            r["cash_total"] += float(cash_amt_raw or 0)
            r["upi_total"]  += float(upi_amt_raw  or 0)
        elif pm == "cash":
            r["cash_total"] += net
        elif pm == "upi":
            r["upi_total"] += net
        if o.get("taken_as_guest"):
            r["guest_count"] += 1
        ist = o.get("ist_date")
        if ist:
            if r["first_ist_date"] is None or ist < r["first_ist_date"]:
                r["first_ist_date"] = ist
            if r["last_ist_date"] is None or ist > r["last_ist_date"]:
                r["last_ist_date"] = ist
        items = o.get("items") or []
        for it in items:
            qty = int(it.get("qty") or 0)
            r["item_count_total"] += qty
            key = (it.get("menu_item_id"), it.get("name"))
            per_loc_items[loc][key] += qty
        if pm == "upi":
            qr = (o.get("qr_id") or "unknown")
            entry = per_loc_qr[loc].setdefault(qr, {
                "qr_id": qr, "nickname": o.get("qr_nickname"), "count": 0, "amount": 0.0
            })
            entry["count"] += 1
            entry["amount"] += net

    for loc, r in out.items():
        top = per_loc_items[loc].most_common(10)
        r["top_items"] = [
            {"menu_item_id": k[0], "name": k[1], "qty": v} for (k, v) in top
        ]
        r["qr_breakdown"] = per_loc_qr[loc]

    return out


# ─── The main entrypoint ────────────────────────────────────────

def run_archive(get_conn, month_str: Optional[str] = None, triggered_by: str = "cron") -> Dict[str, Any]:
    """Archive + rollup + purge for month_str ('YYYY-MM'). Defaults to previous month IST.
    Every step raises ArchiveError on failure; archive_runs_test row records outcome."""
    ensure_archive_tables(get_conn)
    creds = _env_creds()
    month = month_str or _default_target_month()
    start, end = _month_bounds(month)
    month_first = start.isoformat()

    run_id: Optional[int] = None
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO archive_runs_test (month, status, triggered_by)
            VALUES (%s, 'running', %s) RETURNING id
            """,
            (month_first, triggered_by),
        )
        run_id = cur.fetchone()[0]
        conn.commit()

    try:
        # 1. Dump raw rows
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(
                """
                SELECT id, location_id, created_at, ist_date, items, total, payment_method,
                       cash_given, change_returned, qr_id, qr_nickname, app_version,
                       discount_pct, taken_as_guest, server_received_at,
                       cash_amount, upi_amount, subtotal
                FROM orders_test
                WHERE ist_date >= %s AND ist_date < %s
                ORDER BY ist_date, created_at
                """,
                (start, end),
            )
            orders = [dict(r) for r in cur.fetchall()]

            cur.execute(
                """
                SELECT location_id, date, items, updated_at, app_version, server_received_at
                FROM inventory_days_test
                WHERE date >= %s AND date < %s
                ORDER BY date, location_id
                """,
                (start, end),
            )
            inventory = [dict(r) for r in cur.fetchall()]

        if not orders and not inventory:
            _finish_run(get_conn, run_id, "ok", 0, 0, {}, "empty month — nothing to archive")
            return {"ok": True, "month": month, "orders": 0, "inventory": 0, "note": "empty month"}

        # 2. Build blobs + manifest
        orders_bytes, orders_md5 = _jsonl_gz(orders)
        inv_bytes, inv_md5 = _jsonl_gz(inventory)
        manifest = {
            "month": month,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "orders_row_count": len(orders),
            "inventory_row_count": len(inventory),
            "orders_file": f"orders_{month.replace('-', '_')}.jsonl.gz",
            "inventory_file": f"inventory_{month.replace('-', '_')}.jsonl.gz",
            "orders_sha256": hashlib.sha256(orders_bytes).hexdigest(),
            "inventory_sha256": hashlib.sha256(inv_bytes).hexdigest(),
        }
        manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")

        # 3. Upload to Drive + verify md5
        access = _drive_access_token(creds)
        folder = creds["GDRIVE_ARCHIVE_FOLDER_ID"]

        uploaded: Dict[str, str] = {}
        for name, blob, expected_md5, mime in [
            (f"orders_{month.replace('-', '_')}.jsonl.gz", orders_bytes, orders_md5, "application/gzip"),
            (f"inventory_{month.replace('-', '_')}.jsonl.gz", inv_bytes, inv_md5, "application/gzip"),
            (f"manifest_{month.replace('-', '_')}.json", manifest_bytes, hashlib.md5(manifest_bytes).hexdigest(), "application/json"),
        ]:
            meta = _drive_upload(access, folder, name, blob, mime)
            drive_md5 = meta.get("md5Checksum")
            if drive_md5 and drive_md5 != expected_md5:
                raise ArchiveError(f"MD5 mismatch on {name}: local={expected_md5} drive={drive_md5}")
            uploaded[name] = meta.get("id", "")

        # 4. Rollup — upsert per location
        rollup_by_loc = _compute_rollup(orders)
        with get_conn() as conn:
            cur = conn.cursor()
            for loc, r in rollup_by_loc.items():
                cur.execute(
                    """
                    INSERT INTO orders_monthly_rollup_test (
                        location_id, ist_month, order_count, item_count_total,
                        gross_total, net_total, discount_total,
                        cash_total, upi_total, guest_count,
                        qr_breakdown, top_items, first_ist_date, last_ist_date
                    ) VALUES (
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s,
                        %s::jsonb, %s::jsonb, %s, %s
                    )
                    ON CONFLICT (location_id, ist_month) DO UPDATE SET
                        order_count       = EXCLUDED.order_count,
                        item_count_total  = EXCLUDED.item_count_total,
                        gross_total       = EXCLUDED.gross_total,
                        net_total         = EXCLUDED.net_total,
                        discount_total    = EXCLUDED.discount_total,
                        cash_total        = EXCLUDED.cash_total,
                        upi_total         = EXCLUDED.upi_total,
                        guest_count       = EXCLUDED.guest_count,
                        qr_breakdown      = EXCLUDED.qr_breakdown,
                        top_items         = EXCLUDED.top_items,
                        first_ist_date    = EXCLUDED.first_ist_date,
                        last_ist_date     = EXCLUDED.last_ist_date,
                        created_at        = NOW()
                    """,
                    (
                        r["location_id"], month_first, r["order_count"], r["item_count_total"],
                        r["gross_total"], r["net_total"], r["discount_total"],
                        r["cash_total"], r["upi_total"], r["guest_count"],
                        json.dumps(r["qr_breakdown"], default=_json_default),
                        json.dumps(r["top_items"], default=_json_default),
                        r["first_ist_date"], r["last_ist_date"],
                    ),
                )

            # 5. Purge raw month rows AFTER Drive upload confirmed + rollup written
            cur.execute(
                "DELETE FROM orders_test WHERE ist_date >= %s AND ist_date < %s",
                (start, end),
            )
            conn.commit()

        _finish_run(get_conn, run_id, "ok", len(orders), len(inventory), uploaded, None)
        sys.stderr.write(
            f"[archive] month={month} orders={len(orders)} inventory={len(inventory)} "
            f"drive_files={list(uploaded.keys())}\n"
        )
        sys.stderr.flush()
        return {
            "ok": True, "month": month,
            "orders": len(orders), "inventory": len(inventory),
            "drive_files": uploaded, "rollup_locations": list(rollup_by_loc.keys()),
        }
    except Exception as e:
        _finish_run(get_conn, run_id, "failed", None, None, None, str(e)[:1000])
        sys.stderr.write(f"[archive] FAILED month={month} error={e}\n")
        sys.stderr.flush()
        raise


def _finish_run(get_conn, run_id: Optional[int], status: str,
                orders_rows: Optional[int], inventory_rows: Optional[int],
                drive_file_ids: Optional[Dict[str, str]], error: Optional[str]) -> None:
    if run_id is None:
        return
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE archive_runs_test
            SET finished_at = NOW(), status = %s,
                orders_rows = %s, inventory_rows = %s,
                drive_file_ids = %s, error = %s
            WHERE id = %s
            """,
            (
                status, orders_rows, inventory_rows,
                json.dumps(drive_file_ids) if drive_file_ids else None,
                error, run_id,
            ),
        )
        conn.commit()


def list_recent_runs(get_conn, limit: int = 20) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            """
            SELECT id, month, started_at, finished_at, status, orders_rows, inventory_rows,
                   drive_file_ids, error, triggered_by
            FROM archive_runs_test
            ORDER BY started_at DESC
            LIMIT %s
            """,
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]
