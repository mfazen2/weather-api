import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from fetch import (
    FetchRequest,
    S3Fetcher,
    ScanReference,
    utc_calendar_days,
)


def make_reference(timestamp: datetime) -> ScanReference:
    key = (
        "unidata-nexrad-level2/"
        f"{timestamp:%Y/%m/%d}/KIND/"
        f"KIND{timestamp:%Y%m%d_%H%M%S}_V06"
    )
    return ScanReference(
        station="KIND",
        timestamp_utc=timestamp,
        s3_key=key,
    )


def daily_prefix(station: str, day) -> str:
    return (
        f"unidata-nexrad-level2/{day:%Y/%m/%d}/{station}/"
    )


class FakeS3FS:
    def __init__(self, keys_by_prefix=None, contents=None):
        self.keys_by_prefix = keys_by_prefix or {}
        self.contents = contents or {}
        self.find_calls = []
        self.open_calls = []

    def find(self, prefix):
        self.find_calls.append(prefix)
        return list(self.keys_by_prefix.get(prefix, ()))

    def open(self, key, mode="rb"):
        self.open_calls.append(key)
        content = self.contents.get(key, b"radar-data")
        return io.BytesIO(content)

    def info(self, *args, **kwargs):
        raise AssertionError(
            "S3Fetcher.download must not issue a HEAD/info request"
        )


def make_fetcher(
    tmp_dir: Path,
    fs: FakeS3FS,
    *,
    max_workers: int = 4,
    listing_cache_ttl: float = 60.0,
    cache_max_bytes: int = 1024 * 1024,
) -> S3Fetcher:
    fetcher = object.__new__(S3Fetcher)
    fetcher._cache_dir = tmp_dir.resolve()
    fetcher._cache_dir.mkdir(parents=True, exist_ok=True)
    fetcher._max_workers = max_workers
    fetcher._listing_cache_ttl = listing_cache_ttl
    fetcher._cache_max_bytes = cache_max_bytes
    fetcher._listing_cache = {}
    fetcher._listing_lock = Lock()
    fetcher._fs = fs
    return fetcher


class S3FetcherOptimizationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_download_cache_hit_avoids_network_and_writes_meta(self):
        reference = make_reference(
            datetime(2026, 9, 27, 14, 0, tzinfo=timezone.utc)
        )
        fs = FakeS3FS(contents={reference.s3_key: b"abcdef"})
        fetcher = make_fetcher(self.tmp_dir, fs)

        first = fetcher.download(reference)
        self.assertEqual(first.byte_size, 6)
        self.assertEqual(fs.open_calls, [reference.s3_key])
        meta_path = S3Fetcher._meta_path(first.local_path)
        self.assertTrue(meta_path.is_file())
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["size"], 6)
        self.assertEqual(meta["s3_key"], reference.s3_key)

        second = fetcher.download(reference)
        self.assertEqual(second.byte_size, 6)
        self.assertEqual(fs.open_calls, [reference.s3_key])

    def test_legacy_cache_entry_is_reused_without_network(self):
        reference = make_reference(
            datetime(2026, 9, 27, 14, 0, tzinfo=timezone.utc)
        )
        fs = FakeS3FS()
        fetcher = make_fetcher(self.tmp_dir, fs)
        dest = fetcher._local_path(reference)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"legacy-cache")

        scan = fetcher.download(reference)
        self.assertEqual(scan.byte_size, len(b"legacy-cache"))
        self.assertEqual(fs.open_calls, [])
        self.assertTrue(S3Fetcher._meta_path(dest).is_file())

    def test_corrupt_cache_metadata_triggers_redownload(self):
        reference = make_reference(
            datetime(2026, 9, 27, 14, 0, tzinfo=timezone.utc)
        )
        fs = FakeS3FS(contents={reference.s3_key: b"fresh"})
        fetcher = make_fetcher(self.tmp_dir, fs)
        first = fetcher.download(reference)
        meta_path = S3Fetcher._meta_path(first.local_path)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["size"] = 999
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        second = fetcher.download(reference)
        self.assertEqual(second.byte_size, 5)
        self.assertEqual(len(fs.open_calls), 2)

    def test_discover_skips_extra_midnight_day_and_caches_listings(self):
        day1 = datetime(2026, 9, 27, 23, 30, tzinfo=timezone.utc)
        day2 = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)
        day3 = datetime(2026, 9, 29, 0, 0, tzinfo=timezone.utc)
        ref1 = make_reference(day1)
        ref2 = make_reference(day2)
        ref3 = make_reference(day3)
        keys_by_prefix = {
            daily_prefix("KIND", day1.date()): [ref1.s3_key],
            daily_prefix("KIND", day2.date()): [ref2.s3_key],
            daily_prefix("KIND", day3.date()): [ref3.s3_key],
        }
        fs = FakeS3FS(keys_by_prefix=keys_by_prefix)
        fetcher = make_fetcher(self.tmp_dir, fs, max_workers=2)

        request = FetchRequest(
            station="KIND",
            start_utc=datetime(2026, 9, 27, 23, 0, tzinfo=timezone.utc),
            end_utc=datetime(2026, 9, 29, 0, 0, tzinfo=timezone.utc),
        )
        first = fetcher.discover(request)
        self.assertEqual([ref.s3_key for ref in first], [
            ref1.s3_key,
            ref2.s3_key,
        ])
        self.assertEqual(len(fs.find_calls), 2)
        self.assertNotIn(daily_prefix("KIND", day3.date()), fs.find_calls)

        second = fetcher.discover(request)
        self.assertEqual(
            [ref.s3_key for ref in second],
            [ref1.s3_key, ref2.s3_key],
        )
        # Listing results are served from the short-lived cache.
        self.assertEqual(len(fs.find_calls), 2)

    def test_calendar_days_handles_exact_midnight_end(self):
        start = datetime(2026, 9, 27, 12, 0, tzinfo=timezone.utc)
        end = datetime(2026, 9, 28, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            [day.day for day in utc_calendar_days(start, end)],
            [27],
        )

    def test_prune_cache_removes_oldest_and_preserves_special_dirs(self):
        fs = FakeS3FS()
        fetcher = make_fetcher(
            self.tmp_dir,
            fs,
            listing_cache_ttl=0,
            cache_max_bytes=7,
        )
        base = self.tmp_dir / "KIND" / "2026" / "09" / "27"
        base.mkdir(parents=True)
        old_file = base / "old_scan"
        middle_file = base / "middle_scan"
        new_file = base / "new_scan"
        old_file.write_bytes(b"aaaa")
        middle_file.write_bytes(b"bbbb")
        new_file.write_bytes(b"cccc")
        old_meta = S3Fetcher._meta_path(old_file)
        old_meta.write_text("{}", encoding="utf-8")

        os.utime(old_file, (1000, 1000))
        os.utime(middle_file, (2000, 2000))
        os.utime(new_file, (3000, 3000))

        maps_dir = self.tmp_dir / "maps"
        maps_dir.mkdir()
        map_file = maps_dir / "KIND_map.png"
        map_file.write_bytes(b"map-data")

        rendered_dir = self.tmp_dir / "rendered"
        rendered_dir.mkdir()
        frame_file = rendered_dir / "frame.png"
        frame_file.write_bytes(b"frame-data")

        removed = fetcher.prune_cache()

        self.assertEqual(removed, 2)
        self.assertFalse(old_file.exists())
        self.assertFalse(old_meta.exists())
        self.assertFalse(middle_file.exists())
        self.assertTrue(new_file.exists())
        self.assertTrue(map_file.exists())
        self.assertTrue(frame_file.exists())


if __name__ == "__main__":
    unittest.main()
