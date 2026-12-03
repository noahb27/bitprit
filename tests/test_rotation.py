import gzip
import io
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from quarter_hour.archive import verify_backup
from quarter_hour.disk import WARNING_BYTES, storage_status
from quarter_hour.journal import PaperWorker
from quarter_hour.policy import Policy
from quarter_hour.rotation import ArchiveError, FolderArchive, Rotation, S3Archive
from quarter_hour.storage import Store
from quarter_hour.worker import run_worker

from .fixtures import result_for, snapshot


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.local = Path(self.enterContext(tempfile.TemporaryDirectory()))
        other = next((p for p in (Path("/tmp"), Path("/dev/shm"), Path.cwd())
                      if p.is_dir() and p.stat().st_dev != self.local.stat().st_dev), None)
        if other is None:
            self.skipTest("rotation requires a separate test filesystem")
        self.archive = Path(self.enterContext(tempfile.TemporaryDirectory(dir=other)))
        self.rotation = Rotation(FolderArchive(self.archive), self.archive)
        self.store = self.enterContext(Store(self.local / "research.sqlite3", incremental_vacuum=True))
        now = time.time()
        complete = snapshot(start=now - 30 * 3600, ordinal=1)
        pending = snapshot(start=now - 10 * 3600, ordinal=2)
        worker = PaperWorker(self.store, Policy())
        for sample in (complete, pending):
            self.store.save_market(sample.market)
            worker.record(self.store.save_snapshot(sample), now=sample.at)
        self.assertTrue(self.store.save_result(complete.market, result_for(complete)))
        for i in range(16):
            self.store.raw("completed", complete.at, complete.at + i, 200, "x" * 80_000)
        self.store.raw("pending", pending.at, pending.at, 200, "must remain on-volume")
        self.limit = WARNING_BYTES + 500_000
        self.assertEqual(storage_status(self.store.path, self.limit)["state"], "warning")

    def test_verifies_restore_and_reclaims_real_volume_bytes(self):
        before = storage_status(self.store.path, self.limit)
        report = self.rotation.reclaim(self.store, self.limit)
        after = storage_status(self.store.path, self.limit)
        self.assertEqual(report["raw_responses_archived"], 16)
        self.assertEqual(after["state"], "ok")
        self.assertGreater(before["volume_file_bytes"] - after["volume_file_bytes"], 1_000_000)
        self.assertEqual(self.store.db.execute("SELECT route FROM raw_responses").fetchone()[0], "pending")
        self.assertEqual(len(list(self.store.snapshots())), 2)
        self.assertEqual(len(self.store.results()), 1)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 2)
        self.assertEqual(self.store.db.execute("SELECT last_sample FROM paper_state").fetchone()[0], 2)
        manifest = json.loads((self.archive / report["manifest"]).read_text())
        restored = self.local / "restored.sqlite3"
        with gzip.open(self.archive / manifest["object"], "rb") as src, restored.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        verified = verify_backup(restored)
        self.assertEqual(verified["sha256"], manifest["sqlite"]["sha256"])
        self.assertEqual(verified["counts"]["raw_responses"], 17)
        self.assertEqual(verified["counts"]["paper_state"], 1)

    def test_interrupted_upload_stops_worker_and_keeps_live_rows(self):
        with patch.object(FolderArchive, "publish", side_effect=OSError("connection lost")), patch(
            "quarter_hour.worker.Collector", return_value=Mock(),
        ) as collector:
            stopped = run_worker(self.store, interval=0.001, timeout=1, cycles=1,
                                 volume_limit_bytes=self.limit, rotation=self.rotation)
        self.assertEqual(stopped["reason"], "ARCHIVE_FAILED")
        collector.return_value.collect.assert_not_called()
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM raw_responses").fetchone()[0], 17)
        self.assertTrue(stopped["shutdown_recorded"])

    def test_bad_readback_blocks_cleanup(self):
        with patch.object(FolderArchive, "read", side_effect=lambda key: io.BytesIO(b"corrupted")):
            with self.assertRaisesRegex(ArchiveError, "incomplete"):
                self.rotation.reclaim(self.store, self.limit)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM raw_responses").fetchone()[0], 17)
        self.assertEqual(list(self.archive.glob("*.manifest.json")), [])

    def test_retries_identical_snapshots_without_replacing_files(self):
        first = self.rotation.archive(self.store.path, 123, 1)
        second = self.rotation.archive(self.store.path, 123, 1)
        self.assertEqual(first, second)
        self.assertEqual(len(list(self.archive.iterdir())), 2)

    def test_restart_after_committed_cleanup_finishes_compaction(self):
        with patch("quarter_hour.rotation.compact", side_effect=[None, OSError("interrupted")]):
            with self.assertRaises(OSError):
                self.rotation.reclaim(self.store, self.limit)
        self.assertEqual(len(list(self.archive.glob("*.manifest.json"))), 1)
        with Store(self.store.path, incremental_vacuum=True) as reopened:
            self.assertTrue(self.rotation.reclaim(reopened, self.limit)["recovered_compaction"])
            self.assertEqual(reopened.db.execute("SELECT COUNT(*) FROM raw_responses").fetchone()[0], 1)
        self.assertEqual(len(list(self.archive.glob("*.manifest.json"))), 1)


class RotationPreflightTests(unittest.TestCase):
    def test_refuses_same_filesystem_and_legacy_database(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            rotation = Rotation(FolderArchive(root), root)
            with Store(root / "legacy.sqlite3") as store:
                with self.assertRaisesRegex(ArchiveError, "off the recorder filesystem"):
                    rotation.check_filesystems(store.path)
                with self.assertRaisesRegex(ValueError, "incremental-vacuum"):
                    Store(store.path, incremental_vacuum=True)

    def test_bucket_adapter_uses_create_only_put_and_reads_existing_object(self):
        try:
            import boto3
            from botocore.response import StreamingBody
            from botocore.stub import ANY, Stubber
        except ImportError:
            self.skipTest("install optional archive dependencies to test S3 requests")
        client = boto3.client("s3", region_name="us-east-1", aws_access_key_id="fixture",
                              aws_secret_access_key="fixture")
        target = S3Archive(client, "archive-fixture", "test")
        key = {"Bucket": "archive-fixture", "Key": "test/archive.gz"}
        request = key | {"Body": ANY, "ContentLength": 3, "IfNoneMatch": "*"}
        with tempfile.TemporaryDirectory() as folder, Stubber(client) as cloud:
            source = Path(folder) / "archive.gz"
            source.write_bytes(b"abc")
            cloud.add_response("put_object", {}, request)
            cloud.add_client_error("put_object", "PreconditionFailed", http_status_code=412,
                                   expected_params=request)
            cloud.add_response("get_object", {"Body": StreamingBody(io.BytesIO(b"abc"), 3)}, key)
            target.publish("archive.gz", source)
            target.publish("archive.gz", source)
            with target.read("archive.gz") as response:
                self.assertEqual(response.read(), b"abc")
            cloud.assert_no_pending_responses()
