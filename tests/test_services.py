import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError

from fetch import (
    FetchRequest,
    S3Fetcher,
    utc_calendar_days,
)
from services import (
    LocationLookupError,
    StationLocator,
    ZipCodeResolver,
    haversine_km,
)


class FakeResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self._data


class FakeOpener:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = []

    def __call__(self, request, timeout=None):
        self.calls.append((request.full_url, timeout))
        if self.error is not None:
            raise self.error
        return FakeResponse(self.payload)


class ZipCodeResolverTests(unittest.TestCase):
    def test_resolve_and_cache(self):
        opener = FakeOpener(
            {
                "places": [
                    {"latitude": "40.1106", "longitude": "-88.2073"}
                ]
            }
        )
        resolver = ZipCodeResolver(opener=opener)
        first = resolver.resolve("61801")
        second = resolver.resolve(" 61801 ")
        self.assertEqual(first, (40.1106, -88.2073))
        self.assertEqual(second, first)
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(
            opener.calls[0][0],
            "https://api.zippopotam.us/us/61801",
        )

    def test_invalid_zip_does_not_call_network(self):
        opener = FakeOpener({})
        resolver = ZipCodeResolver(opener=opener)
        with self.assertRaises(ValueError):
            resolver.resolve("123")
        self.assertEqual(opener.calls, [])

    def test_http_error_becomes_location_lookup_error(self):
        error = HTTPError(
            url="https://example.test",
            code=404,
            msg="Not Found",
            hdrs=None,
            fp=io.BytesIO(b""),
        )
        resolver = ZipCodeResolver(opener=FakeOpener(error=error))
        with self.assertRaises(LocationLookupError):
            resolver.resolve("00000")

    def test_network_error_becomes_location_lookup_error(self):
        resolver = ZipCodeResolver(opener=FakeOpener(error=URLError("offline")))
        with self.assertRaises(LocationLookupError):
            resolver.resolve("61801")

    def test_malformed_payload(self):
        resolver = ZipCodeResolver(opener=FakeOpener({"places": []}))
        with self.assertRaises(LocationLookupError):
            resolver.resolve("61801")


class StationLocatorTests(unittest.TestCase):
    def setUp(self):
        self.locator = StationLocator(
            {
                "KIND": {"lat": 39.735, "lon": -86.282},
                "KILX": {"lat": 40.150, "lon": -89.337},
                "KLSX": {"lat": 38.699, "lon": -90.682},
            }
        )

    def test_nearest_station(self):
        station, distance = self.locator.nearest(40.1106, -88.2073)
        self.assertEqual(station.station, "KILX")
        self.assertLess(distance, 150)

    def test_bloomington_zip_resolves_to_kind_not_tdwr(self):
        locator = StationLocator(
            {
                "KIND": {"lat": 39.735, "lon": -86.282},
                "KILX": {"lat": 40.150, "lon": -89.337},
                "TIDS": {"lat": 39.5978, "lon": -86.4085},
            }
        )
        station, _ = locator.nearest(39.1401, -86.5083)
        self.assertEqual(station.station, "KIND")

    def test_rejects_non_wsr88d_station_ids(self):
        with self.assertRaises(ValueError):
            StationLocator({"TIDS": {"lat": 39.5978, "lon": -86.4085}})

    def test_default_station_table_only_contains_wsr88d_ids(self):
        from services import STATION_RE, load_nexrad_stations

        stations = load_nexrad_stations()
        self.assertTrue(stations)
        for station in stations:
            self.assertRegex(station.station, STATION_RE)

    def test_haversine_symmetry(self):
        a = haversine_km(40.0, -88.0, 41.0, -89.0)
        b = haversine_km(41.0, -89.0, 40.0, -88.0)
        self.assertAlmostEqual(a, b, places=6)

    def test_rejects_invalid_coordinates(self):
        with self.assertRaises(ValueError):
            self.locator.nearest(91.0, 0.0)
        with self.assertRaises(ValueError):
            self.locator.nearest(0.0, 181.0)


class FetchRequestTests(unittest.TestCase):
    def test_normalizes_station_and_times(self):
        request = FetchRequest(
            station=" kind ",
            start_utc=datetime(
                2026, 9, 27, 10, 0,
                tzinfo=timezone.utc,
            ),
            end_utc=datetime(
                2026, 9, 27, 12, 0,
                tzinfo=timezone.utc,
            ),
        )
        self.assertEqual(request.station, "KIND")
        self.assertEqual(request.start_utc.tzinfo, timezone.utc)

    def test_rejects_invalid_station(self):
        with self.assertRaises(ValueError):
            FetchRequest(
                station="INVALID",
                start_utc=datetime(2026, 1, 1, tzinfo=timezone.utc),
                end_utc=datetime(2026, 1, 2, tzinfo=timezone.utc),
            )

    def test_rejects_invalid_time_range(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with self.assertRaises(ValueError):
            FetchRequest(station="KIND", start_utc=now, end_utc=now)
        with self.assertRaises(ValueError):
            FetchRequest(
                station="KIND",
                start_utc=now.replace(tzinfo=None),
                end_utc=now,
            )

    def test_calendar_days_inclusive(self):
        start = datetime(2026, 9, 27, 23, 0, tzinfo=timezone.utc)
        end = datetime(2026, 9, 29, 1, 0, tzinfo=timezone.utc)
        days = list(utc_calendar_days(start, end))
        self.assertEqual([day.day for day in days], [27, 28, 29])

    def test_parse_reference_valid_and_invalid(self):
        ref = S3Fetcher._parse_reference(
            "unidata-nexrad-level2/2026/09/27/KIND/"
            "KIND20260927_140000_V06"
        )
        self.assertIsNotNone(ref)
        self.assertEqual(ref.station, "KIND")
        self.assertEqual(
            ref.timestamp_utc,
            datetime(2026, 9, 27, 14, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(S3Fetcher._parse_reference(
            "unidata-nexrad-level2/2026/09/27/KIND/not-a-scan.txt"
        ))


class RadarServiceTests(unittest.TestCase):
    def test_create_request_resolves_station(self):
        from services import RadarService

        class StubZipResolver:
            def resolve(self, zip_code):
                self.zip_code = zip_code
                return 40.1106, -88.2073

        with tempfile.TemporaryDirectory() as tmp:
            service = RadarService(
                cache_dir=Path(tmp),
                fetcher=object(),
                zip_resolver=StubZipResolver(),
                station_locator=StationLocator(
                    {
                        "KIND": {"lat": 39.735, "lon": -86.282},
                        "KILX": {"lat": 40.150, "lon": -89.337},
                    }
                ),
            )
            start = datetime(2026, 9, 27, 14, 0, tzinfo=timezone.utc)
            end = datetime(2026, 9, 27, 18, 0, tzinfo=timezone.utc)
            request = service.create_request("61801", start, end)
            self.assertEqual(request.station, "KILX")
            self.assertEqual(request.start_utc, start)
            self.assertEqual(request.end_utc, end)


if __name__ == "__main__":
    unittest.main()
