import asyncio
import io
import json
import logging
import os
import sqlite3
import time
import zipfile
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Annotated
from uuid import uuid4

import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from openpyxl import Workbook
from pydantic import BaseModel, Field, StringConstraints

app = FastAPI()
log = logging.getLogger(__name__)

BUCKET = "leap-downloads"
REGION = os.environ.get("S3_REGION")  # not set: the client simulates the download
DB = "downloads.db"
SUPER_USERS = {"ramas"}  # exact names, case-sensitive
MAX_UPLOAD_SECONDS = 2 * 3600  # 2 hours, including the file creation
# counted from creation: keeps a file at least 1 hour after the longest upload
DOWNLOAD_TTL = MAX_UPLOAD_SECONDS + 3600
MB = 1024 * 1024  # bytes
MAX_FILE_SIZE = 50 * 1024 * MB  # 50 GB
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

ReportName = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9_-]+$", max_length=100)
]
ReportDate = Annotated[  # YYYY-MM-DD
    str, StringConstraints(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
]


class SingleDownload(BaseModel):
    """Request body for a single report on a given date."""

    report_date: ReportDate
    report_name: ReportName


class MultipleDownload(BaseModel):
    """Request body for several reports."""

    report_names: list[ReportName] = Field(min_length=1, max_length=50)


class DownloadCancelled(Exception):
    """Raised to stop the upload of a cancelled download."""


SCHEMA = """CREATE TABLE IF NOT EXISTS downloads (
    id TEXT PRIMARY KEY,
    user TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'uploading', 'ready_to_download', 'downloaded', 'error', 'cancelled')),
    progress INTEGER NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
    path TEXT,
    file_name TEXT,
    size_mb REAL,
    created TEXT NOT NULL,
    CHECK (status NOT IN ('ready_to_download', 'downloaded') OR path IS NOT NULL)
)"""


class DownloadStore:
    """Store downloads in a SQLite database."""

    def __init__(self, db: str) -> None:
        """Create the table and mark interrupted uploads as errors.

        Args:
            db: Path of the SQLite file.
        """
        self.db = db
        self._query(SCHEMA)
        columns = {row["name"] for row in self._query("PRAGMA table_info(downloads)")}
        if "progress" not in columns:  # database created by an older version
            self._query(
                "ALTER TABLE downloads ADD COLUMN progress INTEGER NOT NULL "
                "DEFAULT 0 CHECK (progress BETWEEN 0 AND 100)"
            )
            self._query(
                "UPDATE downloads SET progress = 100 "
                "WHERE status = 'ready_to_download'"
            )
        for name, kind in (("file_name", "TEXT"), ("size_mb", "REAL")):
            if name not in columns:  # database created by an older version
                self._query(f"ALTER TABLE downloads ADD COLUMN {name} {kind}")
        table = self._query("SELECT sql FROM sqlite_master WHERE name = 'downloads'")
        if "'downloaded'" not in table[0]["sql"]:
            self._rebuild_table()
        self._query(  # dates saved as YYYY-MM-DD by an older version
            "UPDATE downloads SET created = substr(created, 1, 4) || '-' || "
            "substr(created, 5, 2) || '-' || substr(created, 7) "
            "WHERE created GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9] *'"
        )
        self._query("UPDATE downloads SET status = 'error' WHERE status = 'uploading'")

    def _rebuild_table(self) -> None:
        """Recreate the table with the current constraints, keeping the data.

        SQLite cannot change a CHECK constraint. Everything is done in one
        transaction, undone on error when the connection is closed.
        """
        columns = "id, user, status, progress, path, file_name, size_mb, created"
        conn = sqlite3.connect(self.db, timeout=10)
        try:
            conn.executescript(f"""
                BEGIN IMMEDIATE;
                ALTER TABLE downloads RENAME TO downloads_old;
                {SCHEMA};
                INSERT INTO downloads ({columns})
                    SELECT {columns} FROM downloads_old ORDER BY rowid;
                DROP TABLE downloads_old;
                COMMIT;
            """)
        finally:
            conn.close()

    def _query(self, sql: str, params: tuple = ()) -> list[dict]:
        """Run a SQL statement, commit it and return all rows.

        Rolls back on error and always closes the connection.

        Args:
            sql: SQL statement to run.
            params: Values for the statement placeholders.

        Returns:
            The rows as a list of dicts, empty if there are none.
        """
        conn = sqlite3.connect(self.db, timeout=10)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(sql, params).fetchall()
            conn.commit()
            return [dict(row) for row in rows]
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get(self, download_id: str) -> dict | None:
        """Return a download by ID, or None if it doesn't exist."""
        rows = self._query("SELECT * FROM downloads WHERE id = ?", (download_id,))
        return rows[0] if rows else None

    def list_all(self) -> list[dict]:
        """Return all the downloads of all users, oldest first."""
        return self._query("SELECT * FROM downloads ORDER BY created, rowid")

    def list_cleanable(self, user: str | None = None) -> list[dict]:
        """Return the error, downloaded and cancelled downloads.

        Args:
            user: ID of the owner, or None for all users.
        """
        return self._query(
            "SELECT * FROM downloads WHERE (? IS NULL OR user = ?) "
            "AND status IN ('error', 'downloaded', 'cancelled')",
            (user, user),
        )

    def create(self, user: str) -> str:
        """Create an uploading download and return its ID.

        Args:
            user: ID of the user who owns the download.
        """
        download_id = str(uuid4())
        created = datetime.now(timezone.utc).strftime(DATE_FORMAT)
        self._query(
            "INSERT INTO downloads (id, user, status, created) "
            "VALUES (?, ?, 'uploading', ?)",
            (download_id, user, created),
        )
        return download_id

    def set_progress(self, download_id: str, progress: int) -> None:
        """Store the upload progress, if the download is still uploading.

        Args:
            download_id: ID of the download.
            progress: Percentage uploaded, from 0 to 100.
        """
        self._query(
            "UPDATE downloads SET progress = ? "
            "WHERE id = ? AND status = 'uploading'",
            (progress, download_id),
        )

    def set_ready(
        self, download_id: str, path: str, file_name: str, size_mb: float
    ) -> None:
        """Mark a download as ready to download, if it is still uploading.

        Args:
            download_id: ID of the download.
            path: S3 path of the file.
            file_name: Name of the file.
            size_mb: Size of the file in MB.
        """
        self._query(
            "UPDATE downloads SET status = 'ready_to_download', progress = 100, "
            "path = ?, file_name = ?, size_mb = ? "
            "WHERE id = ? AND status = 'uploading'",
            (path, file_name, size_mb, download_id),
        )

    def set_error(self, download_id: str) -> None:
        """Mark a download as failed, if it is still uploading."""
        self._query(
            "UPDATE downloads SET status = 'error' "
            "WHERE id = ? AND status = 'uploading'",
            (download_id,),
        )

    def set_cancelled(self, download_id: str) -> None:
        """Mark a download as cancelled, if it is still uploading."""
        self._query(
            "UPDATE downloads SET status = 'cancelled' "
            "WHERE id = ? AND status = 'uploading'",
            (download_id,),
        )

    def set_downloaded(self, download_id: str) -> None:
        """Mark a download as downloaded, if it is ready to download."""
        self._query(
            "UPDATE downloads SET status = 'downloaded' "
            "WHERE id = ? AND status = 'ready_to_download'",
            (download_id,),
        )

    def delete(self, download_id: str) -> None:
        """Delete a download, unless it is still uploading."""
        self._query(
            "DELETE FROM downloads WHERE id = ? AND status != 'uploading'",
            (download_id,),
        )

    def cleanup(self) -> None:
        """Delete finished downloads created more than DOWNLOAD_TTL seconds ago.

        Uploading downloads are never deleted.
        """
        limit = datetime.now(timezone.utc) - timedelta(seconds=DOWNLOAD_TTL)
        self._query(
            "DELETE FROM downloads WHERE status != 'uploading' AND created < ?",
            (limit.strftime(DATE_FORMAT),),
        )


store = DownloadStore(DB)


def current_user(
    user: Annotated[str, Query(min_length=1, max_length=100, pattern=r"\S")],
) -> str:
    """Return the user sent by the client in the "user" query parameter.

    Warning: this is not authentication, the client can send any name.
    """
    return user.strip()


def require_super_user(user: str) -> None:
    """Raise a 403 HTTPException if the user is not in SUPER_USERS.

    Warning: the user name is not authenticated.
    """
    if user not in SUPER_USERS:
        raise HTTPException(403, "Super users only")


def check_cancelled(download_id: str) -> None:
    """Raise DownloadCancelled if the download was cancelled or no longer exists."""
    download = store.get(download_id)
    if download is None or download["status"] == "cancelled":
        raise DownloadCancelled


def check_deadline(deadline: float) -> None:
    """Raise TimeoutError if the time.monotonic() deadline has been reached."""
    if time.monotonic() >= deadline:
        raise TimeoutError(f"Upload took more than {MAX_UPLOAD_SECONDS} seconds")


def generate_report(report_name: str, report_date: str | None) -> bytes:
    """Return a report as xlsx bytes.

    Placeholder: replace the rows with the real report data.

    Args:
        report_name: Name of the report.
        report_date: Report date as YYYY-MM-DD, or None if not specified.
    """
    workbook = Workbook()
    workbook.active.append(["report_name", "report_date"])
    workbook.active.append([report_name, report_date])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def build_file(
    download_id: str,
    report_names: list[str],
    report_date: str | None,
    deadline: float,
) -> tuple[str, bytes]:
    """Build one xlsx, or a zip of xlsx files if there are several reports.

    Args:
        download_id: ID of the download, used to check for cancellation.
        report_names: Names of the reports to include.
        report_date: Report date as YYYY-MM-DD, or None if not specified.
        deadline: time.monotonic() value after which the upload fails.

    Returns:
        The file name and its content.
    """
    # file names use YYYYMMDD
    prefix = f"{report_date.replace('-', '')}_" if report_date else ""
    files = {}
    for number, report_name in enumerate(report_names, start=1):
        check_cancelled(download_id)
        check_deadline(deadline)
        # repeated reports need different file names in the zip
        suffix = f"_{number}" if report_names.count(report_name) > 1 else ""
        files[f"{prefix}{report_name}{suffix}.xlsx"] = generate_report(report_name, report_date)

    if len(files) == 1:
        return next(iter(files.items()))

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for file_name, content in files.items():
            archive.writestr(file_name, content)
    return "reports.zip", buffer.getvalue()


def upload_file(
    download_id: str, report_names: list[str], report_date: str | None = None
) -> None:
    """Build the file, simulate a 10-second upload and store the outcome.

    Checks for cancellation every second and never overwrites it. Fails after
    MAX_UPLOAD_SECONDS or if the file is larger than MAX_FILE_SIZE. FastAPI
    runs this function in a separate thread, so it doesn't block the server.

    Args:
        download_id: ID of the download to update.
        report_names: Names of the reports to include.
        report_date: Report date as YYYY-MM-DD, or None if not specified.
    """
    deadline = time.monotonic() + MAX_UPLOAD_SECONDS
    try:
        file_name, content = build_file(
            download_id, report_names, report_date, deadline
        )
        if len(content) > MAX_FILE_SIZE:
            raise ValueError(f"{file_name} is larger than {MAX_FILE_SIZE} bytes")
        key = f"exports/{download_id}/{file_name}"
        print(f"upload {file_name} ({len(content)} bytes)", flush=True)
        steps = 10  # seconds
        for step in range(steps):  # simulates the upload of content to BUCKET/key
            check_cancelled(download_id)
            check_deadline(deadline)
            time.sleep(1)
            store.set_progress(download_id, (step + 1) * 100 // steps)
        # raise RuntimeError("test")  # uncomment to test the error
        size_mb = round(len(content) / MB, 3)
        store.set_ready(download_id, f"s3://{BUCKET}/{key}", file_name, size_mb)
        check_cancelled(download_id)  # cancelled just before the update
    except DownloadCancelled:
        log.info("Download %s cancelled", download_id)
        # with real S3: delete BUCKET/key here, if it was uploaded
    except Exception:
        log.exception("Download %s failed", download_id)
        store.set_error(download_id)


def delete_from_s3(path: str) -> None:
    """Simulate the removal of a file from S3.

    Placeholder: replace with the real S3 delete_object call.

    Args:
        path: S3 path of the file.
    """
    print(f"delete {path}", flush=True)


def remove_download(download: dict) -> bool:
    """Remove the file from S3, then the download from the database.

    If S3 fails, the download is kept so the removal can be retried.

    Args:
        download: Finished download to remove.

    Returns:
        True if it was removed, False if S3 failed.
    """
    if download["path"]:
        try:
            delete_from_s3(download["path"])
        except Exception:
            log.exception("Cannot delete %s", download["path"])
            return False
    store.delete(download["id"])
    return True


def to_message(download_id: str) -> dict:
    """Build the message describing the current state of a download.

    Args:
        download_id: ID of the download.

    Returns:
        A dict whose "type" is "uploading" (with "progress"),
        "ready_to_download" (with the S3 "bucket", "region", "key" and
        "path", "file_name" and "size_mb"),
        "downloaded", "cancelled" or "error" (with "message"). A missing download is reported as an error.
    """
    download = store.get(download_id)
    if download is None:
        return {"type": "error", "message": "Download deleted or expired"}
    if download["status"] == "ready_to_download":
        bucket, _, key = download["path"].removeprefix("s3://").partition("/")
        return {
            "type": "ready_to_download",
            "bucket": bucket,
            "region": REGION,
            "key": key,
            "path": download["path"],
            "file_name": download["file_name"],
            "size_mb": download["size_mb"],
        }
    if download["status"] == "error":
        return {"type": "error", "message": "Upload failed"}
    if download["status"] == "uploading":
        return {"type": "uploading", "progress": download["progress"]}
    return {"type": download["status"]}  # downloaded or cancelled


def start_download(
    tasks: BackgroundTasks,
    user: str,
    report_names: list[str],
    report_date: str | None = None,
) -> dict:
    """Create a download and schedule its upload after the response is sent.

    Args:
        tasks: FastAPI background tasks.
        user: ID of the user who owns the download.
        report_names: Names of the reports to include.
        report_date: Report date as YYYY-MM-DD, or None if not specified.

    Returns:
        A dict containing the new "downloadId".
    """
    store.cleanup()
    download_id = store.create(user)
    tasks.add_task(upload_file, download_id, report_names, report_date)
    return {"downloadId": download_id}


@app.post("/single_download", status_code=202)
def single_download(
    body: SingleDownload, tasks: BackgroundTasks, user: str = Depends(current_user)
) -> dict:
    """Start a download that uploads one report for the given date as xlsx.

    Args:
        body: Report date and name.
        tasks: FastAPI background tasks.
        user: ID of the current user.

    Returns:
        A dict containing the new "downloadId".
    """
    return start_download(tasks, user, [body.report_name], body.report_date)


@app.post("/multiple_download", status_code=202)
def multiple_download(
    body: MultipleDownload, tasks: BackgroundTasks, user: str = Depends(current_user)
) -> dict:
    """Start one download that uploads several reports.

    Produces a zip, or an xlsx if there is only one report. The same report
    can be requested more than once.

    Args:
        body: Report names.
        tasks: FastAPI background tasks.
        user: ID of the current user.

    Returns:
        A dict containing the new "downloadId".
    """
    return start_download(tasks, user, body.report_names)


@app.get("/me")
def get_me(user: str = Depends(current_user)) -> dict:
    """Return the user name and whether the user is a super user."""
    return {"user": user, "isSuperUser": user in SUPER_USERS}


@app.get("/downloads")
def list_downloads() -> list[dict]:
    """Return all the downloads in the database, oldest first.

    Warning: includes the downloads of every user. Restrict it to admins when
    real authentication is added.

    Returns:
        The downloads sorted by creation date.
    """
    return store.list_all()


@app.get("/downloads/table", response_class=HTMLResponse)
def downloads_table() -> str:
    """Return all the downloads as an HTML page that refreshes every 5 seconds.

    Warning: includes the downloads of every user. Restrict it to admins when
    real authentication is added.

    Returns:
        The HTML page, with the oldest downloads first.
    """
    columns = [
        "created", "id", "user", "status", "progress", "file_name", "size_mb", "path"
    ]
    header = "".join(f"<th>{column}</th>" for column in columns)
    rows = "".join(
        "<tr>"
        + "".join(
            f"<td>{'' if download[column] is None else escape(str(download[column]))}</td>"
            for column in columns
        )
        + "</tr>"
        for download in store.list_all()
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="5">
<title>Downloads</title>
<style>
body {{ font-family: sans-serif; margin: 2rem; }}
table {{ border-collapse: collapse; }}
th, td {{ border: 1px solid #ccc; padding: 0.4rem 0.8rem; text-align: left; }}
th {{ background: #eee; }}
</style>
</head>
<body>
<h1>Downloads</h1>
<p>Times are in UTC. Progress is a percentage.</p>
<table><thead><tr>{header}</tr></thead><tbody>{rows}</tbody></table>
</body>
</html>"""


@app.post("/downloads/{download_id}/cancel")
def cancel_download(
    download_id: str, user: str = Depends(current_user), as_admin: bool = False
) -> dict:
    """Cancel a download that is still uploading.

    Cancelling an already cancelled download has no effect.

    Args:
        download_id: ID of the download to cancel.
        user: ID of the current user.
        as_admin: Allow downloads that belong to another user (super users only).

    Returns:
        A dict containing the "downloadId" and its "status".

    Raises:
        HTTPException: 403 if as_admin is set by a non-super user, 404 if the download
            doesn't exist or belongs to another
            user, 409 if it has already finished.
    """
    if as_admin:
        require_super_user(user)
    download = store.get(download_id)
    if download is None or (download["user"] != user and not as_admin):
        raise HTTPException(404)
    store.set_cancelled(download_id)
    download = store.get(download_id)  # it may have finished in the meantime
    if download is None:
        raise HTTPException(404)
    if download["status"] != "cancelled":
        raise HTTPException(409, f"Download is already {download['status']}")
    return {"downloadId": download_id, "status": "cancelled"}


@app.post("/downloads/{download_id}/downloaded")
def confirm_downloaded(download_id: str, user: str = Depends(current_user)) -> dict:
    """Set a download to "downloaded" once the client has its file.

    The download and its S3 file are kept until they are deleted.
    Confirming twice has no effect.

    Args:
        download_id: ID of the download.
        user: ID of the current user.

    Returns:
        A dict containing the "downloadId" and its "status".

    Raises:
        HTTPException: 404 if the download doesn't exist or belongs to another
            user, 409 if the file wasn't ready to download.
    """
    download = store.get(download_id)
    if download is None or download["user"] != user:
        raise HTTPException(404)
    store.set_downloaded(download_id)
    download = store.get(download_id)
    if download is None:
        raise HTTPException(404)
    if download["status"] != "downloaded":
        raise HTTPException(409, f"Download is {download['status']}")
    return {"downloadId": download_id, "status": "downloaded"}


@app.delete("/downloads")
def clean_downloads(
    user: str = Depends(current_user), all_users: bool = False
) -> dict:
    """Delete the error, downloaded and cancelled downloads.


    Their files on S3 are deleted too. If S3 fails for a download, it is
    kept and the others are still deleted.

    Args:
        user: ID of the current user.
        all_users: Delete the downloads of all users (super users only).

    Returns:
        A dict with the number of "deleted" and "failed" downloads.

    Raises:
        HTTPException: 403 if all_users is set by a non-super user.
    """
    if all_users:
        require_super_user(user)
    downloads = store.list_cleanable(None if all_users else user)
    results = [remove_download(d) for d in downloads]
    return {"deleted": results.count(True), "failed": results.count(False)}


@app.delete("/downloads/{download_id}")
def delete_download(
    download_id: str, user: str = Depends(current_user), as_admin: bool = False
) -> dict:
    """Delete a download and its file on S3, stopping the upload if needed.

    The file is removed first: if that fails, the download is kept so the
    deletion can be retried.

    Args:
        download_id: ID of the download to delete.
        user: ID of the current user.
        as_admin: Allow downloads that belong to another user (super users only).

    Returns:
        A dict containing the "downloadId" and its "status".

    Raises:
        HTTPException: 403 if as_admin is set by a non-super user, 404 if the download
            doesn't exist or belongs to another
            user, 502 if S3 fails.
    """
    if as_admin:
        require_super_user(user)
    download = store.get(download_id)
    if download is None or (download["user"] != user and not as_admin):
        raise HTTPException(404)
    store.set_cancelled(download_id)  # stops the upload, if it is running
    download = store.get(download_id)
    if download is None:
        raise HTTPException(404)
    if not remove_download(download):
        raise HTTPException(502, "Cannot delete the file from S3")
    return {"downloadId": download_id, "status": "deleted"}


@app.get("/downloads/{download_id}/events")
async def download_events(
    download_id: str, request: Request, user: str = Depends(current_user)
) -> StreamingResponse:
    """Open an SSE stream that notifies the client of the download outcome.

    Args:
        download_id: ID of the download to follow.
        request: HTTP request, used to detect client disconnection.
        user: ID of the current user.

    Returns:
        A text/event-stream response.

    Raises:
        HTTPException: 404 if the download doesn't exist or belongs to another user.
    """
    download = await asyncio.to_thread(store.get, download_id)
    if download is None or download["user"] != user:
        raise HTTPException(404)

    async def stream() -> AsyncIterator[str]:
        """Yield a "progress" event every second, then the "download" event.

        Stops after the final event or when the client disconnects.
        """
        while not await request.is_disconnected():
            msg = await asyncio.to_thread(to_message, download_id)
            if msg["type"] != "uploading":
                yield f"event: download\ndata: {json.dumps(msg)}\n\n"
                return
            yield f"event: progress\ndata: {json.dumps(msg)}\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def main() -> None:
    """Run the server on http://127.0.0.1:8000 with a single worker."""
    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
