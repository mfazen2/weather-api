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
import threading

from fetch import FetchRequest, S3Fetcher


ZIP_CODE_RE = re.compile(r"^\d{5}$")
POSTAL_CODE_RE = re.compile(r"^(\d{5})(?:-\d{4})?$")
STATION_RE = re.compile(r"^K[A-Z]{3}$")
EARTH_RADIUS_KM = 6371.0
DEFAULT_MAP_RADIUS_KM = 235.0
MAP_IMAGE_SIZE_PX = 3072
MAP_RENDER_DPI = 200
RADAR_IMAGE_SIZE_PX = 1024
RADAR_RENDER_DPI = 100
MAP_CACHE_VERSION = 4
RENDER_CACHE_VERSION = 1
ESRI_BASE_SERVICE = "World_Dark_Gray_Base"
ESRI_REFERENCE_SERVICE = "World_Dark_Gray_Reference"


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


@dataclass(frozen=True, slots=True)
class MapSpec:
    """Geographic extent and projection center shared by map and radar layers."""

    station: str
    latitude: float
    longitude: float
    radius_km: float
    min_lon: float
    max_lon: float
    min_lat: float
    max_lat: float


def make_map_spec(
    station: str,
    latitude: float,
    longitude: float,
    radius_km: float = DEFAULT_MAP_RADIUS_KM,
) -> MapSpec:
    if radius_km <= 0:
        raise ValueError("radius_km must be positive.")
    if not (-90.0 <= latitude <= 90.0):
        raise ValueError("Latitude must be between -90 and 90 degrees.")
    if not (-180.0 <= longitude <= 180.0):
        raise ValueError("Longitude must be between -180 and 180 degrees.")

    lat_delta = radius_km / 110.574
    cos_lat = max(math.cos(math.radians(latitude)), 0.1)
    lon_delta = radius_km / (111.320 * cos_lat)
    return MapSpec(
        station=str(station).strip().upper(),
        latitude=float(latitude),
        longitude=float(longitude),
        radius_km=float(radius_km),
        min_lon=longitude - lon_delta,
        max_lon=longitude + lon_delta,
        min_lat=latitude - lat_delta,
        max_lat=latitude + lat_delta,
    )


@lru_cache(maxsize=1)
def load_major_cities() -> tuple[tuple[str, float, float, int], ...]:
    """Load US cities >=100k population from Natural Earth for map labels."""
    try:
        import cartopy.io.shapereader as shpreader

        shapefile = shpreader.natural_earth(
            resolution="10m",
            category="cultural",
            name="populated_places",
        )
        cities: list[tuple[str, float, float, int]] = []
        for record in shpreader.Reader(shapefile).records():
            attributes = record.attributes
            if attributes.get("ISO_A2") != "US":
                continue
            name = (
                attributes.get("NAME")
                or attributes.get("NAME_EN")
                or attributes.get("NAMEASCII")
            )
            if not name:
                continue
            raw_population = (
                attributes.get("POP_MAX")
                or attributes.get("POP_MIN")
                or 0
            )
            try:
                population = int(raw_population)
            except (TypeError, ValueError):
                continue
            if population < 100_000:
                continue
            geometry = record.geometry
            if geometry is None or geometry.is_empty:
                continue
            cities.append(
                (
                    str(name),
                    float(geometry.x),
                    float(geometry.y),
                    population,
                )
            )
        return tuple(cities)
    except Exception:
        # Offline fallback maps should still render if Natural Earth data is
        # unavailable.
        return ()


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

    def get(self, station: str) -> NexradStation:
        normalized = str(station).strip().upper()
        for candidate in self._stations:
            if candidate.station == normalized:
                return candidate
        raise KeyError(f"Unknown NEXRAD station: {normalized}")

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


class IpLocationResolver:
    """Infers a 5-digit US ZIP code from the caller's public IP address."""

    DEFAULT_ENDPOINTS = (
        "https://ipwho.is/",
        "https://ipinfo.io/json",
    )

    def __init__(
        self,
        *,
        endpoints: tuple[str, ...] = DEFAULT_ENDPOINTS,
        timeout_seconds: float = 8.0,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self._endpoints = endpoints
        self._timeout_seconds = timeout_seconds
        self._opener = opener or urlopen
        self._cached_zip: str | None = None

    def resolve_zip(self) -> str:
        if self._cached_zip is not None:
            return self._cached_zip

        errors: list[str] = []
        for endpoint in self._endpoints:
            request = Request(
                endpoint,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "weather-api/0.1",
                },
            )
            try:
                with self._opener(
                    request,
                    timeout=self._timeout_seconds,
                ) as response:
                    payload = json.load(response)
            except (HTTPError, URLError, TimeoutError, OSError) as exc:
                errors.append(f"{endpoint}: {exc}")
                continue
            except (ValueError, json.JSONDecodeError) as exc:
                errors.append(f"{endpoint}: invalid JSON response")
                continue

            if not isinstance(payload, Mapping):
                errors.append(f"{endpoint}: unexpected response format")
                continue
            if payload.get("success") is False:
                errors.append(
                    f"{endpoint}: {payload.get('message', 'lookup failed')}"
                )
                continue

            raw_postal = payload.get("postal") or payload.get("zip")
            if not isinstance(raw_postal, str):
                errors.append(f"{endpoint}: no postal code returned")
                continue

            match = POSTAL_CODE_RE.fullmatch(raw_postal.strip())
            if match is None:
                errors.append(
                    f"{endpoint}: non-US or invalid postal code {raw_postal!r}"
                )
                continue

            self._cached_zip = match.group(1)
            return self._cached_zip

        detail = "; ".join(errors) if errors else "no endpoints configured"
        raise LocationLookupError(
            f"Could not infer ZIP code from IP address ({detail})."
        )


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
        ip_resolver: IpLocationResolver | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir).expanduser().resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.fetcher = fetcher if fetcher is not None else S3Fetcher(self.cache_dir)
        self.zip_resolver = zip_resolver or ZipCodeResolver()
        self.station_locator = station_locator or StationLocator()
        self.renderer = renderer or RadarRenderer()
        self.ip_resolver = ip_resolver or IpLocationResolver()

    def infer_zip(self) -> str:
        return self.ip_resolver.resolve_zip()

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

    def map_spec_for_station(
        self,
        station_id: str,
        *,
        radius_km: float = DEFAULT_MAP_RADIUS_KM,
    ) -> MapSpec:
        station = self.station_locator.get(station_id)
        return make_map_spec(
            station.station,
            station.latitude,
            station.longitude,
            radius_km=radius_km,
        )

    def base_map_path(self, spec: MapSpec) -> Path:
        return (
            self.cache_dir
            / "maps"
            / (
                f"{spec.station}_{spec.radius_km:.0f}km_"
                f"v{MAP_CACHE_VERSION}.png"
            )
        )

    def detail_map_path(self, spec: MapSpec) -> Path:
        return (
            self.cache_dir
            / "maps"
            / (
                f"{spec.station}_{spec.radius_km:.0f}km_"
                f"detail_v{MAP_CACHE_VERSION}.png"
            )
        )

    def render_base_map(self, spec: MapSpec) -> Path:
        output = self.base_map_path(spec)
        if output.is_file() and output.stat().st_size > 0:
            return output
        return self.renderer.render_base_map(spec, output)

    def render_detail_map(self, spec: MapSpec) -> Path:
        output = self.detail_map_path(spec)
        if output.is_file() and output.stat().st_size > 0:
            return output
        return self.renderer.render_detail_map(spec, output)

    def scan_render_path(
        self,
        scan_path: Path | str,
        *,
        field: str = "reflectivity",
        sweep: int = 0,
        map_spec: MapSpec | None = None,
    ) -> Path:
        if map_spec is None:
            spec_key = "auto"
        else:
            spec_key = (
                f"{map_spec.station}_{map_spec.radius_km:.0f}km"
            )
        safe_field = re.sub(r"[^A-Za-z0-9_.-]", "_", field)
        return (
            self.cache_dir
            / "rendered"
            / (
                f"{Path(scan_path).stem}_{spec_key}_{safe_field}_"
                f"s{sweep}_v{RENDER_CACHE_VERSION}.png"
            )
        )

    def render_scan(
        self,
        scan_path: Path | str,
        *,
        output_path: Path | str | None = None,
        field: str = "reflectivity",
        sweep: int = 0,
        map_spec: MapSpec | None = None,
    ) -> Path:
        if output_path is None:
            output_path = self.scan_render_path(
                scan_path,
                field=field,
                sweep=sweep,
                map_spec=map_spec,
            )
        output = Path(output_path)
        if output.is_file() and output.stat().st_size > 0:
            return output
        return self.renderer.render(
            Path(scan_path),
            output_path=output,
            field=field,
            sweep=sweep,
            map_spec=map_spec,
        )


_PROCESS_RENDERER: "RadarRenderer | None" = None


def render_overlay_job(
    scan_path: str | Path,
    output_path: str | Path,
    map_spec: MapSpec | None,
    field: str = "reflectivity",
    sweep: int = 0,
) -> str:
    """Top-level render worker used by the process pool."""
    output = Path(output_path)
    if output.is_file() and output.stat().st_size > 0:
        return str(output)
    global _PROCESS_RENDERER
    if _PROCESS_RENDERER is None:
        _PROCESS_RENDERER = RadarRenderer()
    _PROCESS_RENDERER.render(
        Path(scan_path),
        output_path=output,
        field=field,
        sweep=sweep,
        map_spec=map_spec,
    )
    return str(output)


class RadarRenderer:
    """Renders a static base map and transparent radar overlays using Py-ART."""

    def __init__(self) -> None:
        self._render_dir: Path | None = None
        self._render_lock = threading.Lock()
        self._overlay_figure = None

    def render_base_map(self, spec: MapSpec, output_path: Path) -> Path:
        return self._render_cached_static_map(
            spec,
            Path(output_path),
            detail=False,
        )

    def render_detail_map(self, spec: MapSpec, output_path: Path) -> Path:
        return self._render_cached_static_map(
            spec,
            Path(output_path),
            detail=True,
        )

    def _render_cached_static_map(
        self,
        spec: MapSpec,
        output: Path,
        *,
        detail: bool,
    ) -> Path:
        output.parent.mkdir(parents=True, exist_ok=True)
        with self._render_lock:
            if output.is_file() and output.stat().st_size > 0:
                return output
            label = "detail map" if detail else "base map"
            try:
                self._render_static_map(
                    spec,
                    output,
                    use_tiles=True,
                    detail=detail,
                )
            except Exception as tile_exc:
                try:
                    self._render_static_map(
                        spec,
                        output,
                        use_tiles=False,
                        detail=detail,
                    )
                except Exception as fallback_exc:
                    raise RadarRenderError(
                        f"Failed to render {label}: "
                        f"{fallback_exc} (tile error: {tile_exc})"
                    ) from fallback_exc
        return output

    @staticmethod
    def _map_tile_zoom(spec: MapSpec) -> int:
        target_m_per_px = spec.radius_km * 2000.0 / MAP_IMAGE_SIZE_PX
        equator_m_per_px = 156543.03392
        tile_zoom = round(
            math.log2(
                equator_m_per_px
                * max(
                    math.cos(math.radians(spec.latitude)),
                    0.1,
                )
                / target_m_per_px
            )
        )
        return max(2, min(18, tile_zoom))

    @staticmethod
    def _esri_tile_layer(service_name: str, desired_tile_form: str):
        import cartopy.io.img_tiles as cimgt

        class _EsriCanvasLayer(cimgt.GoogleWTS):
            def __init__(self) -> None:
                super().__init__(
                    desired_tile_form=desired_tile_form,
                    user_agent="weather-api/0.1",
                    cache=True,
                )
                self._service_name = service_name

            def _image_url(self, tile):
                x, y, z = tile
                return (
                    "https://server.arcgisonline.com/ArcGIS/rest/"
                    f"services/Canvas/{self._service_name}/MapServer/"
                    f"tile/{z}/{y}/{x}"
                )

        return _EsriCanvasLayer()

    def _render_static_map(
        self,
        spec: MapSpec,
        output: Path,
        *,
        use_tiles: bool,
        detail: bool = False,
    ) -> None:
        import matplotlib

        matplotlib.use("Agg", force=True)
        import matplotlib.patheffects as path_effects
        import matplotlib.pyplot as plt
        import cartopy.crs as ccrs

        temp_output = output.with_name(f".{output.name}.tmp.png")
        fig = None
        try:
            fig = plt.figure(
                figsize=(
                    MAP_IMAGE_SIZE_PX / MAP_RENDER_DPI,
                    MAP_IMAGE_SIZE_PX / MAP_RENDER_DPI,
                ),
                dpi=MAP_RENDER_DPI,
            )
            # Use the radar's native Azimuthal Equidistant projection and
            # fixed +/- radius limits so plain matplotlib radar overlays
            # using Py-ART gate x/y coordinates align without reprojection.
            projection = ccrs.AzimuthalEquidistant(
                central_longitude=spec.longitude,
                central_latitude=spec.latitude,
            )
            ax = fig.add_axes([0, 0, 1, 1], projection=projection)
            radius_m = spec.radius_km * 1000.0
            ax.set_xlim(-radius_m, radius_m)
            ax.set_ylim(-radius_m, radius_m)
            ax.set_aspect("equal")

            if use_tiles:
                tile_zoom = self._map_tile_zoom(spec)
                base_layer = self._esri_tile_layer(
                    ESRI_BASE_SERVICE,
                    "RGB",
                )
                ax.add_image(
                    base_layer,
                    tile_zoom,
                    interpolation="bilinear",
                )
                if detail:
                    reference_layer = self._esri_tile_layer(
                        ESRI_REFERENCE_SERVICE,
                        "RGBA",
                    )
                    ax.add_image(
                        reference_layer,
                        tile_zoom,
                        interpolation="bilinear",
                    )
            else:
                ax.set_facecolor("#0d1722")
                ax.gridlines(
                    crs=ccrs.PlateCarree(),
                    draw_labels=False,
                    linewidth=0.4,
                    color="#334a5a",
                    alpha=0.8,
                )
                cos_lat = max(
                    math.cos(math.radians(spec.latitude)),
                    0.1,
                )
                ring_step = 50
                ring_km = ring_step
                while ring_km <= spec.radius_km + 1e-6:
                    lons = []
                    lats = []
                    for index in range(65):
                        angle = 2 * math.pi * index / 64
                        lats.append(
                            spec.latitude
                            + (ring_km / 110.574) * math.sin(angle)
                        )
                        lons.append(
                            spec.longitude
                            + (ring_km / (111.320 * cos_lat))
                            * math.cos(angle)
                        )
                    ax.plot(
                        lons,
                        lats,
                        color="#3d5a6c",
                        linewidth=0.7,
                        transform=ccrs.PlateCarree(),
                    )
                    ring_km += ring_step

            if not detail:
                # Overview maps use large, high-contrast city names so they
                # remain readable at the default zoomed-out presentation.
                placed: list[tuple[float, float]] = []
                for name, city_lon, city_lat, population in load_major_cities():
                    if not (
                        spec.min_lon <= city_lon <= spec.max_lon
                        and spec.min_lat <= city_lat <= spec.max_lat
                    ):
                        continue
                    if any(
                        abs(city_lat - lat) < 0.28
                        and abs(city_lon - lon) < 0.45
                        for lat, lon in placed
                    ):
                        continue
                    placed.append((city_lat, city_lon))
                    if population >= 1_000_000:
                        font_size = 20
                    elif population >= 400_000:
                        font_size = 17
                    elif population >= 150_000:
                        font_size = 14
                    else:
                        font_size = 12
                    ax.plot(
                        [city_lon],
                        [city_lat],
                        marker="o",
                        markersize=3.2,
                        color="#d7e0ea",
                        transform=ccrs.PlateCarree(),
                        zorder=5,
                    )
                    ax.text(
                        city_lon,
                        city_lat,
                        name,
                        transform=ccrs.PlateCarree(),
                        ha="center",
                        va="bottom",
                        fontsize=font_size,
                        fontweight="bold",
                        color="#eef4fa",
                        zorder=6,
                        path_effects=[
                            path_effects.withStroke(
                                linewidth=3.0,
                                foreground="#08111a",
                            )
                        ],
                    )

            ax.plot(
                [spec.longitude],
                [spec.latitude],
                marker="+",
                markersize=14,
                markeredgewidth=2.0,
                color="#ffd166",
                transform=ccrs.PlateCarree(),
                zorder=7,
            )
            ax.text(
                0.5,
                0.015,
                (
                    "Offline map"
                    if not use_tiles
                    else "Esri, HERE, Garmin"
                )
                + f"  |  Radar {spec.station}",
                transform=ax.transAxes,
                ha="center",
                va="bottom",
                color="#aab7c4",
                fontsize=8,
            )

            ax.set_axis_off()
            fig.savefig(
                temp_output,
                format="png",
                dpi=MAP_RENDER_DPI,
                pad_inches=0,
                facecolor="#0b1620",
            )
            temp_output.replace(output)
        except Exception:
            try:
                temp_output.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        finally:
            if fig is not None:
                plt.close(fig)

    def render(
        self,
        scan_path: Path,
        *,
        output_path: Path | str | None = None,
        field: str = "reflectivity",
        sweep: int = 0,
        map_spec: MapSpec | None = None,
        ray_stride: int | None = None,
        gate_stride: int | None = None,
    ) -> Path:
        if not scan_path.is_file():
            raise RadarRenderError(f"Scan file does not exist: {scan_path}")

        with self._render_lock:
            try:
                import matplotlib

                matplotlib.use("Agg", force=True)
                import matplotlib.pyplot as plt
                import numpy as np
                import pyart
            except Exception as exc:  # pragma: no cover - optional dependency
                raise RadarRenderError(
                    "Py-ART and matplotlib are required "
                    "to render radar scans."
                ) from exc

            if output_path is None:
                render_dir = self._render_dir or scan_path.parent
                output = render_dir / f"{scan_path.stem}.png"
            else:
                output = Path(output_path)

            output.parent.mkdir(parents=True, exist_ok=True)

            try:
                # Only decode the sweep that will actually be rendered.
                radar = pyart.io.read_nexrad_archive(
                    str(scan_path),
                    scans=[sweep],
                )
            except Exception as exc:
                raise RadarRenderError(
                    f"Failed to read radar archive {scan_path.name}: {exc}"
                ) from exc

            fields = list(radar.fields)
            if not fields:
                raise RadarRenderError("Radar scan contains no data fields.")

            selected_field = field if field in radar.fields else fields[0]

            if map_spec is None:
                latitude = float(radar.latitude["data"][0])
                longitude = float(radar.longitude["data"][0])
                map_spec = make_map_spec(
                    str(
                        radar.metadata.get(
                            "instrument_name",
                            "RADAR",
                        )
                    ),
                    latitude,
                    longitude,
                )

            try:
                sweep_slice = radar.get_slice(sweep)
                data = radar.fields[selected_field]["data"][sweep_slice]
                if radar.antenna_transition is not None:
                    in_transition = radar.antenna_transition[sweep_slice]
                    data = data[in_transition != 1]
                data = np.ma.masked_invalid(data)
                x, y, _ = radar.get_gate_x_y_z(
                    sweep,
                    edges=True,
                    filter_transitions=True,
                )
                x = np.asarray(x)
                y = np.asarray(y)
            except Exception as exc:
                raise RadarRenderError(
                    f"Failed to extract radar sweep {sweep}: {exc}"
                ) from exc

            ray_stride = (
                max(1, int(ray_stride))
                if ray_stride is not None
                else max(1, math.ceil(data.shape[0] / RADAR_IMAGE_SIZE_PX))
            )
            gate_stride = (
                max(1, int(gate_stride))
                if gate_stride is not None
                else max(
                    1,
                    math.ceil(data.shape[1] / RADAR_IMAGE_SIZE_PX),
                )
            )

            try:
                if (
                    x.shape[0] == data.shape[0] + 1
                    and x.shape[1] == data.shape[1] + 1
                ):
                    row_idx = (
                        list(range(0, data.shape[0], ray_stride))
                        + [data.shape[0]]
                    )
                    col_idx = (
                        list(range(0, data.shape[1], gate_stride))
                        + [data.shape[1]]
                    )
                    x = x[row_idx][:, col_idx]
                    y = y[row_idx][:, col_idx]
                    data = data[::ray_stride, ::gate_stride]
                    shading = "flat"
                elif x.shape == data.shape:
                    x = x[::ray_stride, ::gate_stride]
                    y = y[::ray_stride, ::gate_stride]
                    data = data[::ray_stride, ::gate_stride]
                    shading = "nearest"
                else:
                    shading = "auto"
            except Exception as exc:
                raise RadarRenderError(
                    f"Failed to prepare radar mesh: {exc}"
                ) from exc

            fig = self._overlay_figure
            if fig is None:
                fig = plt.figure(
                    figsize=(
                        RADAR_IMAGE_SIZE_PX / RADAR_RENDER_DPI,
                        RADAR_IMAGE_SIZE_PX / RADAR_RENDER_DPI,
                    ),
                    dpi=RADAR_RENDER_DPI,
                )
                self._overlay_figure = fig
            fig.clear()
            fig.patch.set_alpha(0)
            try:
                ax = fig.add_axes([0, 0, 1, 1])
                ax.patch.set_alpha(0)
                ax.set_axis_off()
                radius_m = map_spec.radius_km * 1000.0
                ax.set_xlim(-radius_m, radius_m)
                ax.set_ylim(-radius_m, radius_m)
                ax.set_aspect("equal")
                ax.pcolormesh(
                    x,
                    y,
                    data,
                    vmin=-20,
                    vmax=64,
                    cmap=(
                        "NWSRef"
                        if selected_field == "reflectivity"
                        else "viridis"
                    ),
                    edgecolors="face",
                    shading=shading,
                    rasterized=True,
                )
                fig.savefig(
                    output,
                    format="png",
                    dpi=RADAR_RENDER_DPI,
                    transparent=True,
                    pad_inches=0,
                    facecolor="none",
                )
            except Exception as exc:
                raise RadarRenderError(
                    f"Failed to render radar scan {scan_path.name}: {exc}"
                ) from exc

        return output
