"""Prepare checked attachments and close their files even on disconnect."""

import os
from shutil import copyfileobj
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from fastapi.responses import StreamingResponse

from . import backup, export
from .db import _SCHEMA_VERSION, _database_operation, _database_path


class Attachment(StreamingResponse):
    def __init__(self, file, name, media_type):
        self.file = file
        super().__init__(
            self.chunks(), media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{name}"',
                     "Content-Length": str(os.fstat(file.fileno()).st_size),
                     "X-Accel-Buffering": "no"},
        )

    async def chunks(self):
        while chunk := self.file.read(64 * 1024):
            yield chunk

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.file.close()


def prepare(path, kind, stamp, check_revision):
    db = _database_path(path)
    if kind == "csv":
        file = TemporaryFile(dir=db.parent)
        try:
            counts = export.write_archive(db, file, check_revision=check_revision)
            return Attachment(file, f"planner-export-{stamp}.zip", "application/zip"), sum(counts.values())
        except BaseException:
            file.close()
            raise

    def before_copy(connection):
        check_revision(export.revision(connection))
        pages = connection.execute("PRAGMA page_count").fetchone()[0]
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        export.check_size(pages * page_size)

    with (_database_operation(backup.FAILURE),
          TemporaryDirectory(prefix=".planner-download-", dir=db.parent) as directory):
        target = Path(directory) / "backup.sqlite"
        _, counts = backup._checked_copy(db, target, expected_version=_SCHEMA_VERSION,
                                         before_copy=before_copy)
        export.check_size(target.stat().st_size)
        file = TemporaryFile(dir=db.parent)
        try:
            with target.open("rb") as source:
                copyfileobj(source, file)
            file.seek(0)
            attachment = Attachment(file, f"planner-backup-{stamp}.sqlite", "application/vnd.sqlite3")
        except BaseException:
            file.close()
            raise
    return attachment, sum(counts[table] for table in export.TABLES)
