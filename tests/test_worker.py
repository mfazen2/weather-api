import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from fetch import (
    DownloadedScan,
    FetchRequest,
    FetchStatus,
    ScanReference,
)
from worker import FetchWorker


def make_request() -> FetchRequest:
    return FetchRequest(
        station="KIND",
        start_utc=datetime(2026, 9, 27, 14, 0, tzinfo=timezone.utc),
        end_utc=datetime(2026, 9, 27, 18, 0, tzinfo=timezone.utc),
    )


def make_reference(index: int) -> ScanReference:
    return ScanReference(
        station="KIND",
        timestamp_utc=datetime(
            2026, 9, 27, 14 + index, 0, tzinfo=timezone.utc
        ),
        s3_key=(
            "unidata-nexrad-level2/2026/09/27/KIND/"
            f"KIND20260927_1{index}0000_V06"
        ),
    )


class FakeFetcher:
    def __init__(self, tmp_dir: Path, references, fail_keys=(), delay=0.0):
        self._tmp_dir = tmp_dir
        self._references = references
        self._fail_keys = set(fail_keys)
        self._delay = delay
        self.discover_calls = 0
        self.download_calls = 0

    def discover(self, request):
        self.discover_calls += 1
        return list(self._references)

    def download(self, reference):
        import time

        self.download_calls += 1
        if self._delay:
            time.sleep(self._delay)
        if reference.s3_key in self._fail_keys:
            raise RuntimeError("simulated download failure")
        filename = reference.s3_key.rsplit("/", 1)[-1]
        path = self._tmp_dir / filename
        path.write_bytes(b"radar-data")
        return DownloadedScan(
            station=reference.station,
            timestamp_utc=reference.timestamp_utc,
            s3_key=reference.s3_key,
            local_path=path,
            byte_size=path.stat().st_size,
        )


class FetchWorkerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.references = [make_reference(i) for i in range(3)]

    def tearDown(self):
        self._tmp.cleanup()

    def test_success_reports_progress_and_result(self):
        progress = []
        finished = []
        errors = []
        fetcher = FakeFetcher(self.tmp_dir, self.references)

        worker = FetchWorker(
            fetcher,
            make_request(),
            on_progress=progress.append,
            on_finished=finished.append,
            on_error=errors.append,
        )
        worker.start()
        result = worker.wait(5)

        self.assertIsNotNone(result)
        self.assertEqual(result.status, FetchStatus.SUCCEEDED)
        self.assertEqual(len(result.scans), 3)
        self.assertEqual(result.failures, ())
        self.assertFalse(errors)
        self.assertEqual(len(finished), 1)
        stages = [event.stage for event in progress]
        self.assertIn("discovering", stages)
        self.assertIn("discovered", stages)
        self.assertEqual(stages.count("downloaded"), 3)
        downloaded_events = [
            event for event in progress if event.stage == "downloaded"
        ]
        self.assertEqual(downloaded_events[-1].completed, 3)
        self.assertEqual(downloaded_events[-1].total, 3)
        self.assertTrue(
            all(event.scan is not None for event in downloaded_events)
        )

    def test_partial_failure(self):
        failing_key = self.references[1].s3_key
        fetcher = FakeFetcher(
            self.tmp_dir,
            self.references,
            fail_keys=[failing_key],
        )

        worker = FetchWorker(fetcher, make_request())
        worker.start()
        result = worker.wait(5)

        self.assertEqual(result.status, FetchStatus.PARTIALLY_SUCCEEDED)
        self.assertEqual(len(result.scans), 2)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.failures[0].stage, "download")

    def test_cancel_during_download(self):
        holder = {}
        progress = []

        def on_progress(event):
            progress.append(event)
            if event.stage == "downloaded" and event.completed == 1:
                holder["worker"].cancel()

        fetcher = FakeFetcher(self.tmp_dir, self.references)
        worker = FetchWorker(
            fetcher,
            make_request(),
            on_progress=on_progress,
            max_workers=1,
        )
        holder["worker"] = worker
        worker.start()
        result = worker.wait(5)

        self.assertEqual(result.status, FetchStatus.CANCELLED)
        self.assertEqual(len(result.scans), 1)
        self.assertLess(fetcher.download_calls, 3)

    def test_cancel_before_start_skips_discovery(self):
        fetcher = FakeFetcher(self.tmp_dir, self.references)
        worker = FetchWorker(fetcher, make_request())
        worker.cancel()
        worker.start()
        result = worker.wait(5)

        self.assertEqual(result.status, FetchStatus.CANCELLED)
        self.assertEqual(result.scans, ())
        self.assertEqual(fetcher.discover_calls, 0)

    def test_request_factory_error_calls_on_error(self):
        errors = []

        def failing_factory():
            raise RuntimeError("lookup failed")

        worker = FetchWorker(
            fetcher=object(),
            request_factory=failing_factory,
            on_error=errors.append,
        )
        worker.start()
        result = worker.wait(5)

        self.assertIsNone(result)
        self.assertEqual(len(errors), 1)
        self.assertIn("lookup failed", str(errors[0]))
        self.assertTrue(worker.done)

    def test_requires_request_or_factory(self):
        with self.assertRaises(ValueError):
            FetchWorker(object())
        with self.assertRaises(ValueError):
            FetchWorker(
                object(),
                make_request(),
                request_factory=make_request,
            )


if __name__ == "__main__":
    unittest.main()
