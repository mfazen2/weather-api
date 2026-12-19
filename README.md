# weather-api

This is a radar-api replacement/clone project & joint UI for a simple weather app & radar viewer.

## Architecture

- `fetch.py` — NEXRAD Level-II S3 discovery/download, request/result dataclasses, and `S3FetchJob`. Discovery uses cached parallel day listings; downloads run concurrently, reuse validated local cache entries without network HEAD requests, and prune old cached scans with an LRU size limit.
- `worker.py` — background `FetchWorker` with progress events, per-scan streaming callbacks, and cancellation.
- `services.py` — ZIP/IP-to-radar resolution (`ZipCodeResolver`, `IpLocationResolver`, `StationLocator`), `RadarService`, cached static base maps, and georeferenced transparent radar overlays (`RadarRenderer`). Overlays use the radar's native Azimuthal Equidistant projection, read only the requested sweep, adaptively downsample gates/rays, cache rendered frame PNGs, and can render in parallel worker processes.
- `map_view.py` — `RadarMapView`, a `QGraphicsView` scene with a static base-map layer and radar overlay layer supporting zoom/pan.
- `app.py` — PyQt6 desktop UI wired to `RadarService` and `FetchWorker`.
- `test_req.py` — manual end-to-end S3 fetch smoke script.

## Running the UI

Requires a Python 3.10+ environment with Py-ART, matplotlib, s3fs, and PyQt6 (for example `radar_env_new` with PyQt6 installed):

```bash
python app.py
```

The app starts in dark mode and attempts to infer your ZIP code from your public IP address (you can also click **Use My IP**). Enter or confirm a 5-digit US ZIP code, choose a UTC time range of at least one hour, and submit. The nearest NEXRAD station is resolved automatically, scans are downloaded to `~/.cache/weatherpy/radar`, and all scans are rendered as animation frames with **Previous / Play-Pause / Next** controls.

Frames begin rendering as soon as individual scans finish downloading, so the latest radar is displayed while remaining scans continue in the background. Playback includes speed controls (`0.25x` to `4x`), and the UTC timestamp of the displayed frame appears in the top-right corner of the map viewport. Radar overlays are drawn on top of a georeferenced Esri Dark Gray canvas base map centered on the selected NEXRAD station. The overview map is rendered at 3072x3072 pixels with large, high-contrast major-city labels and cached in `~/.cache/weatherpy/radar/maps`; a second static detail map with Esri reference labels for smaller cities and towns is loaded and swapped in automatically once you zoom past 2.5x. Panning, zooming, and playback transform the existing static map and frame images without re-fetching or re-rendering either map layer. Rendered frames are cached under `rendered/`, and old downloaded scans are evicted with an LRU size limit (default 1 GB). Each rendered radar overlay is transparent, shares the same extent and projection as the map layers, and is scaled to the map scene. Use the mouse wheel or **- / +** buttons to zoom, drag to pan, and double-click or **Reset View** to reset the view.

## Tests

```bash
python -m unittest discover -s tests -v
```
