from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import json
import math
import re

from fetch import FetchRequest, S3Fetcher


ZIP_CODE_RE = re.compile(r"^\d{5}$")
STATION_RE = re.compile(r"^K[A-Z]{3}$")
EARTH_RADIUS_KM = 6371.0


class LocationLookupError(RuntimeError):
    """Raised when a ZIP code cannot be resolved to coordinates."""


class RadarRenderError(RuntimeError):
    """Raised when a downloaded radar scan cannot be rendered."""


@dataclass(frozen=True, slots=True)
class NexradStation:
    station: str
    latitude: float
    longitude: float


@dataclass(frozen=True, slots=True)
class ResolvedRadar:
    zip_code: str
    latitude: float
    longitude: float
    station: NexradStation
    distance_km: float


def haversine_km(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
) -> float:
    """Great-circle distance between two points in kilometers."""
    lat1_rad = math.radians(lat1)
    lon1_rad = math.radians(lon1)
    lat2_rad = math.radians(lat2)
    lon2_rad = math.radians(lon2)

    dlat = lat2_rad - lat1_rad
    dlon = lon2_rad - lon1_rad

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1_rad)
        * math.cos(lat2_rad)
        * math.sin(dlon / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


@lru_cache(maxsize=1)
def load_nexrad_stations() -> tuple[NexradStation, ...]:
    """Load NEXRAD station coordinates from Py-ART's bundled station table."""
    try:
        from pyart.io import nexrad_common
    except Exception as exc:  # pragma: no cover - depends on optional dependency
        raise RuntimeError(
            "Py-ART is required to look up NEXRAD radar stations."
        ) from exc

    raw_locations = getattr(nexrad_common, "NEXRAD_LOCATIONS", None)
    if raw_locations is None:
        get_locations = getattr(nexrad_common, "get_nexrad_locations", None)
        if callable(get_locations):
            raw_locations = get_locations()

    if not raw_locations:
        raise RuntimeError("NEXRAD station locations are unavailable.")

    stations: list[NexradStation] = []
    if isinstance(raw_locations, Mapping):
        for station, entry in raw_locations.items():
            latitude, longitude = _station_coordinates(entry)
            stations.append(
                NexradStation(
                    station=str(station).strip().upper(),
                    latitude=latitude,
                    longitude=longitude,
                )
            )
    else:
        for entry in raw_locations:
            station, latitude, longitude = _station_entry(entry)
            stations.append(
                NexradStation(
                    station=station,
                    latitude=latitude,
                    longitude=longitude,
                )
            )

    # Py-ART's table also includes TDWR and international sites whose IDs do
    # not match the WSR-88D `K[A-Z]{3}` format accepted by FetchRequest.
    stations = [
        station
        for station in stations
        if STATION_RE.fullmatch(station.station)
    ]

    if not stations:
        raise RuntimeError("No usable NEXRAD station locations were found.")

    return tuple(stations)


def _station_coordinates(entry: Any) -> tuple[float, float]:
    if isinstance(entry, Mapping):
        latitude = entry.get("lat", entry.get("latitude"))
        longitude = entry.get("lon", entry.get("longitude"))
    elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
        latitude, longitude = entry[0], entry[1]
    else:
        latitude = getattr(entry, "lat", getattr(entry, "latitude", None))
        longitude = getattr(entry, "lon", getattr(entry, "longitude", None))

    if latitude is None or longitude is None:
        raise ValueError("Station entry is missing latitude/longitude.")
    return float(latitude), float(longitude)


def _station_entry(entry: Any) -> tuple[str, float, float]:
    if isinstance(entry, Mapping):
        station = entry.get("station", entry.get("id", entry.get("name")))
        latitude, longitude = _station_coordinates(entry)
    else:
        station = getattr(entry, "station", getattr(entry, "id", None))
        latitude, longitude = _station_coordinates(entry)
    if station is None:
        raise ValueError("Station entry is missing an identifier.")
    return str(station).strip().upper(), latitude, longitude


class StationLocator:
    """Finds the nearest NEXRAD station for a latitude/longitude pair."""

    def __init__(
        self,
        stations: Mapping[str, Any] | list[Any] | tuple[Any, ...] | None = None,
    ) -> None:
        if stations is None:
            self._stations = load_nexrad_stations()
        elif isinstance(stations, Mapping):
            candidates = tuple(
                NexradStation(
                    station=str(station).strip().upper(),
                    latitude=_station_coordinates(entry)[0],
                    longitude=_station_coordinates(entry)[1],
                )
                for station, entry in stations.items()
            )
            self._stations = tuple(
                station
                for station in candidates
                if STATION_RE.fullmatch(station.station)
            )
        else:
            candidates = tuple(
                NexradStation(
                    station=station,
                    latitude=latitude,
                    longitude=longitude,
                )
                for station, latitude, longitude in (
                    _coerce_station_item(item) for item in stations
                )
            )
            self._stations = tuple(
                station
                for station in candidates
                if STATION_RE.fullmatch(station.station)
            )

        if not self._stations:
            raise ValueError(
                "At least one WSR-88D station matching K[A-Z]{3} is required."
            )

    @property
    def stations(self) -> tuple[NexradStation, ...]:
        return self._stations

    def nearest(self, latitude: float, longitude: float) -> tuple[NexradStation, float]:
        if not (-90.0 <= latitude <= 90.0):
            raise ValueError("Latitude must be between -90 and 90 degrees.")
        if not (-180.0 <= longitude <= 180.0):
            raise ValueError("Longitude must be between -180 and 180 degrees.")

        best_station: NexradStation | None = None
        best_distance = math.inf
        for station in self._stations:
            distance = haversine_km(
                latitude,
                longitude,
                station.latitude,
                station.longitude,
            )
            if distance < best_distance:
                best_station = station
                best_distance = distance

        assert best_station is not None
        return best_station, best_distance


def _coerce_station_item(item: Any) -> tuple[str, float, float]:
    if isinstance(item, NexradStation):
        return item.station, item.latitude, item.longitude
    if isinstance(item, Mapping):
        station = item.get("station", item.get("id"))
        latitude, longitude = _station_coordinates(item)
    elif isinstance(item, (list, tuple)) and len(item) >= 3:
        station, latitude, longitude = item[0], float(item[1]), float(item[2])
    else:
        station = getattr(item, "station", getattr(item, "id", None))
        latitude, longitude = _station_coordinates(item)
    if station is None:
        raise ValueError("Station item is missing an identifier.")
    return str(station).strip().upper(), float(latitude), float(longitude)


class ZipCodeResolver:
    """Resolves a US ZIP code to latitude/longitude using zippopotam.us."""

    DEFAULT_ENDPOINT = "https://api.zippopotam.us/us/{zip_code}"

    def __init__(
        self,
        *,
        endpoint: str = DEFAULT_ENDPOINT,
        timeout_seconds: float = 10.0,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self._endpoint = endpoint
        self._timeout_seconds = timeout_seconds
        self._opener = opener or urlopen
        self._cache: dict[str, tuple[float, float]] = {}

    def resolve(self, zip_code: str) -> tuple[float, float]:
        normalized = zip_code.strip()
        if not ZIP_CODE_RE.fullmatch(normalized):
            raise ValueError("ZIP code must be exactly 5 digits.")

        cached = self._cache.get(normalized)
        if cached is not None:
            return cached

        url = self._endpoint.format(zip_code=normalized)
        request = Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "weather-api/0.1",
            },
        )
        try:
            with self._opener(request, timeout=self._timeout_seconds) as response:
                payload = json.load(response)
        except HTTPError as exc:
            raise LocationLookupError(
                f"ZIP code {normalized} was not found (HTTP {exc.code})."
            ) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise LocationLookupError(
                f"Could not reach the geocoding service: {exc}"
            ) from exc
        except (ValueError, json.JSONDecodeError) as exc:
            raise LocationLookupError(
                "The geocoding service returned an invalid response."
            ) from exc

        try:
            place = payload["places"][0]
            latitude = float(place["latitude"])
            longitude = float(place["longitude"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LocationLookupError(
                f"No location data found for ZIP code {normalized}."
            ) from exc

        coordinates = (latitude, longitude)
        self._cache[normalized] = coordinates
        return coordinates


class RadarService:
    """High-level service coordinating ZIP resolution, fetching, and rendering."""

    def __init__(
        self,
        cache_dir: Path | str,
        *,
        fetcher: Any | None = None,
        zip_resolver: ZipCodeResolver | None = None,
        station_locator: StationLocator | None = None,
        renderer: "RadarRenderer | None" = None,
    ) -> None:
        self.cache_dir = Path(cache_dir).expanduser().resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.fetcher = fetcher if fetcher is not None else S3Fetcher(self.cache_dir)
        self.zip_resolver = zip_resolver or ZipCodeResolver()
        self.station_locator = station_locator or StationLocator()
        self.renderer = renderer or RadarRenderer()

    def resolve(self, zip_code: str) -> ResolvedRadar:
        latitude, longitude = self.zip_resolver.resolve(zip_code)
        station, distance_km = self.station_locator.nearest(latitude, longitude)
        return ResolvedRadar(
            zip_code=zip_code.strip(),
            latitude=latitude,
            longitude=longitude,
            station=station,
            distance_km=distance_km,
        )

    def create_request(
        self,
        zip_code: str,
        start_utc: datetime,
        end_utc: datetime,
    ) -> FetchRequest:
        resolved = self.resolve(zip_code)
        return FetchRequest(
            station=resolved.station.station,
            start_utc=start_utc,
            end_utc=end_utc,
        )

    def render_scan(
        self,
        scan_path: Path | str,
        *,
        output_path: Path | str | None = None,
        field: str = "reflectivity",
        sweep: int = 0,
    ) -> Path:
        return self.renderer.render(
            Path(scan_path),
            output_path=output_path,
            field=field,
            sweep=sweep,
        )


class RadarRenderer:
    """Renders a NEXRAD Level-II scan to a PNG image using Py-ART."""

    def __init__(self) -> None:
        self._render_dir: Path | None = None

    def render(
        self,
        scan_path: Path,
        *,
        output_path: Path | str | None = None,
        field: str = "reflectivity",
        sweep: int = 0,
    ) -> Path:
        if not scan_path.is_file():
            raise RadarRenderError(f"Scan file does not exist: {scan_path}")

        try:
            import matplotlib

            matplotlib.use("Agg", force=True)
            import matplotlib.pyplot as plt
            import pyart
        except Exception as exc:  # pragma: no cover - optional dependency
            raise RadarRenderError(
                "Py-ART and matplotlib are required to render radar scans."
            ) from exc

        if output_path is None:
            render_dir = self._render_dir or scan_path.parent
            output = render_dir / f"{scan_path.stem}.png"
        else:
            output = Path(output_path)

        output.parent.mkdir(parents=True, exist_ok=True)

        try:
            radar = pyart.io.read_nexrad_archive(str(scan_path))
        except Exception as exc:
            raise RadarRenderError(
                f"Failed to read radar archive {scan_path.name}: {exc}"
            ) from exc

        fields = list(radar.fields)
        if not fields:
            raise RadarRenderError("Radar scan contains no data fields.")

        selected_field = field if field in radar.fields else fields[0]

        fig = plt.figure(figsize=(8, 8), dpi=100)
        try:
            display = pyart.graph.RadarDisplay(radar)
            display.plot_ppi(
                selected_field,
                sweep=sweep,
                vmin=-20,
                vmax=64,
                cmap="NWSRef" if selected_field == "reflectivity" else "viridis",
                title=(
                    f"{radar.metadata.get('instrument_type', 'Radar')} "
                    f"{selected_field} sweep {sweep}"
                ),
                colorbar_flag=True,
            )
            fig.tight_layout()
            fig.savefig(output, bbox_inches="tight")
        except Exception as exc:
            raise RadarRenderError(
                f"Failed to render radar scan {scan_path.name}: {exc}"
            ) from exc
        finally:
            plt.close(fig)

        return output
