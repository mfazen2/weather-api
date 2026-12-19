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
    IpLocationResolver,
    LocationLookupError,
    MapSpec,
    RadarRenderer,
    StationLocator,
    ZipCodeResolver,
    haversine_km,
    make_map_spec,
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


class SequenceOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, request, timeout=None):
        self.calls.append((request.full_url, timeout))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class IpLocationResolverTests(unittest.TestCase):
    def test_resolves_and_caches_zip(self):
        opener = SequenceOpener(
            [FakeResponse({"success": True, "postal": "47401"})]
        )
        resolver = IpLocationResolver(opener=opener)
        self.assertEqual(resolver.resolve_zip(), "47401")
        self.assertEqual(resolver.resolve_zip(), "47401")
        self.assertEqual(len(opener.calls), 1)

    def test_normalizes_zip_plus_four(self):
        opener = SequenceOpener(
            [FakeResponse({"postal": "61801-1234"})]
        )
        resolver = IpLocationResolver(opener=opener)
        self.assertEqual(resolver.resolve_zip(), "61801")

    def test_falls_back_to_second_endpoint(self):
        opener = SequenceOpener(
            [
                FakeResponse({"success": False, "message": "reserved range"}),
                FakeResponse({"postal": "47401"}),
            ]
        )
        resolver = IpLocationResolver(
            endpoints=("https://first.test/", "https://second.test/"),
            opener=opener,
        )
        self.assertEqual(resolver.resolve_zip(), "47401")
        self.assertEqual(
            [call[0] for call in opener.calls],
            ["https://first.test/", "https://second.test/"],
        )

    def test_rejects_non_us_postal_code(self):
        opener = SequenceOpener(
            [
                FakeResponse({"postal": "SW1A 1AA"}),
                FakeResponse({"postal": ""}),
            ]
        )
        resolver = IpLocationResolver(
            endpoints=("https://first.test/", "https://second.test/"),
            opener=opener,
        )
        with self.assertRaises(LocationLookupError):
            resolver.resolve_zip()

    def test_network_errors_fall_through_to_failure(self):
        opener = SequenceOpener(
            [URLError("offline"), URLError("still offline")]
        )
        resolver = IpLocationResolver(
            endpoints=("https://first.test/", "https://second.test/"),
            opener=opener,
        )
        with self.assertRaises(LocationLookupError):
            resolver.resolve_zip()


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

    def test_get_by_station_id(self):
        station = self.locator.get("kind")
        self.assertEqual(station.station, "KIND")
        self.assertAlmostEqual(station.latitude, 39.735)
        with self.assertRaises(KeyError):
            self.locator.get("KZZZ")


class MapSpecTests(unittest.TestCase):
    def test_spec_is_centered_and_spans_ground_distance(self):
        spec = make_map_spec("kind", 39.1401, -86.5083, radius_km=200.0)
        self.assertEqual(spec.station, "KIND")
        self.assertLess(spec.min_lat, spec.latitude)
        self.assertGreater(spec.max_lat, spec.latitude)
        self.assertLess(spec.min_lon, spec.longitude)
        self.assertGreater(spec.max_lon, spec.longitude)
        # Longitude degrees are smaller near 39N, so the span is wider.
        self.assertGreater(
            spec.max_lon - spec.min_lon,
            spec.max_lat - spec.min_lat,
        )
        self.assertAlmostEqual(
            (spec.min_lat + spec.max_lat) / 2,
            spec.latitude,
        )
        self.assertAlmostEqual(
            (spec.min_lon + spec.max_lon) / 2,
            spec.longitude,
        )

    def test_spec_validates_inputs(self):
        with self.assertRaises(ValueError):
            make_map_spec("KIND", 39.0, -86.0, radius_km=0)
        with self.assertRaises(ValueError):
            make_map_spec("KIND", 95.0, -86.0)
        with self.assertRaises(ValueError):
            make_map_spec("KIND", 39.0, -200.0)

    def test_base_and_detail_maps_are_cached_after_first_render(self):
        class StubRenderer:
            def __init__(self):
                self.calls = 0
                self.detail_calls = 0

            def render_base_map(self, spec, output_path):
                self.calls += 1
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"static-map")
                return output_path

            def render_detail_map(self, spec, output_path):
                self.detail_calls += 1
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(b"detail-map")
                return output_path

        from services import RadarService

        stub = StubRenderer()
        with tempfile.TemporaryDirectory() as tmp:
            service = RadarService(
                cache_dir=Path(tmp),
                fetcher=object(),
                station_locator=StationLocator(
                    {"KIND": {"lat": 39.735, "lon": -86.282}}
                ),
                renderer=stub,
            )
            spec = service.map_spec_for_station("KIND")
            self.assertIsInstance(spec, MapSpec)
            self.assertEqual(spec.station, "KIND")
            first = service.render_base_map(spec)
            second = service.render_base_map(spec)
            self.assertEqual(first, second)
            self.assertTrue(first.is_file())
            self.assertEqual(stub.calls, 1)

            detail_first = service.render_detail_map(spec)
            detail_second = service.render_detail_map(spec)
            self.assertEqual(detail_first, detail_second)
            self.assertTrue(detail_first.is_file())
            self.assertEqual(stub.detail_calls, 1)

    def test_render_scan_reuses_cached_frame_png(self):
        from services import RadarService

        class StubRenderer:
            def __init__(self):
                self.render_calls = 0

            def render(
                self,
                scan_path,
                *,
                output_path=None,
                field="reflectivity",
                sweep=0,
                map_spec=None,
            ):
                self.render_calls += 1
                output = Path(output_path)
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(b"frame")
                return output

        with tempfile.TemporaryDirectory() as tmp:
            scan_path = Path(tmp) / "KIND20260927_140000_V06"
            scan_path.write_bytes(b"scan")
            stub = StubRenderer()
            service = RadarService(
                cache_dir=Path(tmp) / "cache",
                fetcher=object(),
                station_locator=StationLocator(
                    {"KIND": {"lat": 39.735, "lon": -86.282}}
                ),
                renderer=stub,
            )
            spec = service.map_spec_for_station("KIND")
            first = service.render_scan(scan_path, map_spec=spec)
            second = service.render_scan(scan_path, map_spec=spec)
            self.assertEqual(first, second)
            self.assertTrue(first.is_file())
            self.assertEqual(stub.render_calls, 1)

    def test_map_extent_matches_radar_overlay_render_settings(self):
        from services import (
            MAP_IMAGE_SIZE_PX,
            MAP_RENDER_DPI,
            RADAR_IMAGE_SIZE_PX,
            RADAR_RENDER_DPI,
        )

        self.assertEqual(MAP_IMAGE_SIZE_PX, 3072)
        self.assertEqual(MAP_RENDER_DPI, 200)
        self.assertEqual(RADAR_IMAGE_SIZE_PX, 1024)
        self.assertEqual(RADAR_RENDER_DPI, 100)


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

    def test_infer_zip_delegates_to_ip_resolver(self):
        from services import RadarService

        class StubIpResolver:
            def resolve_zip(self):
                return "47401"

        with tempfile.TemporaryDirectory() as tmp:
            service = RadarService(
                cache_dir=Path(tmp),
                fetcher=object(),
                ip_resolver=StubIpResolver(),
            )
            self.assertEqual(service.infer_zip(), "47401")


if __name__ == "__main__":
    unittest.main()
