"""Archive verified snapshots before reclaiming older raw-response pages."""

import gzip
import json
import os
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .archive import backup_database, file_summary, new_output, verify_backup
from .disk import WARNING_BYTES, existing_directory, storage_status
from .journal import paper_state

RETAIN_SECONDS = 6 * 3600
BLOCK_SIZE = 1024 * 1024


class ArchiveError(ValueError):
    """The recorder must pause until an archive or storage problem is resolved."""


@dataclass(frozen=True)
class FolderArchive:
    path: Path

    def publish(self, key, source):
        destination = self.path / key
        try:
            with new_output(destination) as temporary:
                with source.open("rb") as src, temporary.open("wb") as dst:
                    shutil.copyfileobj(src, dst, BLOCK_SIZE)
                    dst.flush()
                    os.fsync(dst.fileno())
        except FileExistsError:
            pass  # The caller will verify the bytes before trusting an existing object.
        if os.name == "posix":
            descriptor = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def read(self, key):
        return (self.path / key).open("rb")


@dataclass(frozen=True)
class S3Archive:
    client: object
    bucket: str
    prefix: str

    def key(self, name):
        return f"{self.prefix}/{name}" if self.prefix else name

    def publish(self, key, source):
        from botocore.exceptions import ClientError

        try:
            with source.open("rb") as data:
                self.client.put_object(
                    Bucket=self.bucket, Key=self.key(key), Body=data,
                    ContentLength=source.stat().st_size, IfNoneMatch="*",
                )
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                raise ArchiveError("could not publish archive to the bucket") from exc

    def read(self, key):
        return self.client.get_object(Bucket=self.bucket, Key=self.key(key))["Body"]


@dataclass(frozen=True)
class Rotation:
    destination: FolderArchive | S3Archive
    staging: Path

    @classmethod
    def from_environment(cls):
        directory = os.getenv("QUARTER_HOUR_ARCHIVE_DIR")
        bucket = os.getenv("QUARTER_HOUR_ARCHIVE_BUCKET")
        if not directory and not bucket:
            return None
        if directory and bucket:
            raise ArchiveError("choose one archive destination")
        if directory:
            destination = FolderArchive(Path(directory).resolve(strict=True))
        else:
            try:
                import boto3
                from botocore.config import Config
            except ImportError as exc:
                raise ArchiveError("install requirements-archive.txt for bucket archiving") from exc
            endpoint = os.getenv("QUARTER_HOUR_ARCHIVE_ENDPOINT")
            if endpoint and not endpoint.startswith("https://"):
                raise ArchiveError("archive bucket endpoint must use HTTPS")
            addressing = os.getenv("QUARTER_HOUR_ARCHIVE_ADDRESSING_STYLE", "path")
            if addressing not in ("path", "virtual"):
                raise ArchiveError("archive bucket addressing style must be path or virtual")
            destination = S3Archive(
                boto3.client("s3", endpoint_url=endpoint, config=Config(
                    connect_timeout=10, read_timeout=60, retries={"total_max_attempts": 2},
                    s3={"addressing_style": addressing},
                )),
                bucket, os.getenv("QUARTER_HOUR_ARCHIVE_PREFIX", "quarter-hour").strip("/"),
            )
        staging = Path(os.getenv("QUARTER_HOUR_ARCHIVE_STAGING", tempfile.gettempdir())).resolve(strict=True)
        return cls(destination, staging)

    def check_filesystems(self, database):
        source_device = existing_directory(database.parent).stat().st_dev
        directories = [self.staging]
        if isinstance(self.destination, FolderArchive):
            directories.append(self.destination.path)
        for directory in directories:
            if not directory.is_dir() or directory.stat().st_dev == source_device:
                raise ArchiveError("archive destination and staging must be off the recorder filesystem")

    def archive(self, database, cutoff, last_id) -> str:
        self.check_filesystems(database)
        with tempfile.TemporaryDirectory(dir=self.staging, prefix="quarter-hour-archive-") as folder:
            root = Path(folder)
            snapshot = root / "recordings.sqlite3"
            report = backup_database(database, snapshot, off_volume=True)
            for field in ("saved_to", "created_utc"):
                report.pop(field)
            compressed = root / "snapshot.gz"
            with snapshot.open("rb") as src, compressed.open("wb") as dst:
                with gzip.GzipFile(filename="", mode="wb", fileobj=dst, mtime=0) as stream:
                    shutil.copyfileobj(src, stream, BLOCK_SIZE)
            snapshot.unlink()
            stored = file_summary(compressed)
            key = f'{report["sha256"]}-{stored["sha256"]}.sqlite3.gz'
            self.destination.publish(key, compressed)
            compressed.unlink()
            self.verify_object(key, snapshot, report, stored)

            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({
                "format": 1, "object": key, "sqlite": report, "compressed": stored,
                "raw_cleanup": {"received_before": cutoff, "through_id": last_id},
            }, sort_keys=True), encoding="utf-8")
            # The manifest includes the cleanup boundary and is published last.
            manifest_key = f'{file_summary(manifest)["sha256"]}.manifest.json'
            self.destination.publish(manifest_key, manifest)
            expected = manifest.read_bytes()
            with closing(self.destination.read(manifest_key)) as remote:
                if remote.read(len(expected) + 1) != expected:
                    raise ArchiveError("archive manifest read-back differs")
        return manifest_key

    def verify_object(self, key, snapshot, report, stored):
        # Bound both compressed download and decompression using local sizes.
        received = snapshot.with_suffix(".gz")
        with closing(self.destination.read(key)) as remote, received.open("wb") as local:
            copy_exact(remote, local, stored["bytes"])
        if file_summary(received) != stored:
            raise ArchiveError("compressed archive checksum differs")
        with gzip.open(received, "rb") as remote, snapshot.open("xb") as local:
            copy_exact(remote, local, report["bytes"])
        verified = verify_backup(snapshot)
        if any(verified[field] != value for field, value in report.items()):
            raise ArchiveError("restored archive differs from the SQLite backup")

    def reclaim(self, store, volume_limit):
        """Hold the writer lock from snapshot through deletion of the verified rows."""
        self.check_filesystems(store.path)
        if store.db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
            raise ArchiveError("automatic rotation requires an incremental-vacuum database")
        compact(store.db)
        reading = storage_status(store.path, volume_limit)
        if reading["state"] == "stop":
            raise ArchiveError("volume headroom is below the archive safety reserve")
        if reading["headroom_bytes"] > WARNING_BYTES:
            return {"recovered_compaction": True}
        # Scrubbing each deleted overflow page could grow the WAL by the full
        # payload size before compaction. These rows contain public responses.
        secure_delete = store.db.execute("PRAGMA secure_delete").fetchone()[0]
        store.db.execute("PRAGMA secure_delete=OFF")
        try:
            manifest, removed = self.archive_and_remove(store)
        finally:
            store.db.execute(f"PRAGMA secure_delete={secure_delete}")
        compact(store.db)
        return {"manifest": manifest, "raw_responses_archived": removed}

    def archive_and_remove(self, store):
        with store.transaction():
            cutoff = eligible_before(store)
            last_id = store.db.execute(
                "SELECT MAX(id) FROM raw_responses WHERE received < ?", (cutoff,),
            ).fetchone()[0]
            if last_id is None:
                raise ArchiveError("no older raw responses can be safely archived")
            try:
                manifest = self.archive(store.path, cutoff, last_id)
            except Exception as exc:
                # Avoid logging provider URLs or credential details.
                if isinstance(exc, ArchiveError):
                    raise
                raise ArchiveError(f"archive transfer or verification failed ({type(exc).__name__})") from exc
            removed = store.db.execute(
                "DELETE FROM raw_responses WHERE id <= ? AND received < ?", (last_id, cutoff),
            ).rowcount
            store.quality(time.time(), "RAW_ARCHIVED", manifest=manifest, rows=removed, cutoff=cutoff)
        return manifest, removed


def copy_exact(source, destination, size):
    remaining = size
    while remaining:
        block = source.read(min(remaining, BLOCK_SIZE))
        if not block:
            raise ArchiveError("archive download is incomplete")
        destination.write(block)
        remaining -= len(block)
    if source.read(1):
        raise ArchiveError("archive is larger than expected")


def eligible_before(store):
    cutoff = time.time() - RETAIN_SECONDS
    unresolved = store.db.execute(
        "SELECT MIN(m.opens) FROM markets m LEFT JOIN results r ON r.ticker=m.ticker WHERE r.ticker IS NULL",
    ).fetchone()[0]
    state, _ = paper_state(store)
    protected = [unresolved]
    if state.intent:
        protected.append(state.intent.market.opens)
    if state.position:
        protected.append(state.position.order.market.opens)
    # Raw responses have no market foreign key. Keep a full extra window before
    # the oldest protected market to cover metadata fetched ahead of its open.
    return min([cutoff, *(opens - 900 for opens in protected if opens is not None)])


def compact(db: sqlite3.Connection):
    def checkpoint():
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise ArchiveError("SQLite reader prevented the archive checkpoint")

    checkpoint()
    while free := db.execute("PRAGMA freelist_count").fetchone()[0]:
        db.execute("PRAGMA incremental_vacuum(256)").fetchall()
        checkpoint()
        if db.execute("PRAGMA freelist_count").fetchone()[0] >= free:
            raise ArchiveError("SQLite could not reclaim free pages")
