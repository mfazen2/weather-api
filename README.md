# weather-api

This is a radar-api replacement/clone project & joint UI for a simple weather app & radar viewer.

## Architecture

- `fetch.py` — NEXRAD Level-II S3 discovery/download, request/result dataclasses, and `S3FetchJob`.
- `worker.py` — background `FetchWorker` with progress events and cancellation.
- `services.py` — ZIP-to-radar resolution (`ZipCodeResolver`, `StationLocator`), `RadarService`, and Py-ART scan rendering (`RadarRenderer`).
- `app.py` — PyQt6 desktop UI wired to `RadarService` and `FetchWorker`.
- `test_req.py` — manual end-to-end S3 fetch smoke script.

## Running the UI

Requires a Python 3.10+ environment with Py-ART, matplotlib, s3fs, and PyQt6 (for example `radar_env_new` with PyQt6 installed):

```bash
python app.py
```

Enter a 5-digit US ZIP code, choose a UTC time range of at least one hour, and submit. The nearest NEXRAD station is resolved automatically, scans are downloaded to `~/.cache/weatherpy/radar`, and the latest scan is rendered in the display.

## Tests

```bash
python -m unittest discover -s tests -v
```
