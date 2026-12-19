from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone, date, timedelta
from collections.abc import Iterator
from pathlib import Path
import s3fs
from threading import Event, Lock
from enum import Enum, auto
import json
import re
import shutil
import time


TRANSFER_CHUNK_SIZE = 4 * 1024 * 1024
DEFAULT_MAX_WORKERS = 4
DEFAULT_LISTING_CACHE_TTL = 60.0
DEFAULT_CACHE_MAX_BYTES = 1024 * 1024 * 1024
DEFAULT_S3_MAX_ATTEMPTS = 3

NEXRAD_FILENAME_RE = re.compile(
    r"^"
    r"(?P<station>K[A-Z]{3})"
    r"(?P<date>\d{8})"
    r"_"
    r"(?P<time>\d{6})"
    r"_V\d{2}"
    r"$"
)

@dataclass(frozen=True, slots=True)
class FetchRequest:
    station: str
    start_utc: datetime
    end_utc: datetime
    network: str = "NEXRAD"


    #validate fields (primarily debug)
    def __post_init__(self) -> None:
        station = self.station.strip().upper()
        start_utc = self.start_utc
        end_utc = self.end_utc

      

        if not re.fullmatch(r"K[A-Z]{3}", station):
            raise ValueError(
                "Invalid station formatting : station ID must fit WSR-88D standards, i.e. KIND."
                )
        if start_utc.tzinfo is None or end_utc.tzinfo is None:
            raise ValueError(
                "Times must be timezone aware."
                )

        start_utc = start_utc.astimezone(timezone.utc)
        end_utc = end_utc.astimezone(timezone.utc)
        if end_utc <= start_utc:
            raise ValueError(
                "Invalid time : end_utc must be later than start_utc."
            )
        if self.network != "NEXRAD":
            """TODO"""
            raise ValueError(
                "This fetcher does not currently support this network."
            )
        object.__setattr__(self,"station", station)
        object.__setattr__(self, "start_utc", start_utc)
        object.__setattr__(self, "end_utc", end_utc)




class FetchStatus(Enum):
    PENDING = auto()
    DISCOVERING = auto()
    DOWNLOADING = auto()
    SUCCEEDED = auto()
    PARTIALLY_SUCCEEDED = auto()
    FAILED = auto()
    CANCELLED = auto()

@dataclass(frozen=True, slots=True)
class ScanReference:
    station: str
    timestamp_utc: datetime
    s3_key: str
    @property
    def source_uri(self) -> str:
        return f"s3://{self.s3_key}"

@dataclass(frozen=True, slots=True)
class DownloadedScan:
    station: str
    timestamp_utc: datetime
    s3_key: str
    local_path: Path
    byte_size: int
    network: str = "NEXRAD"
    source_format: str = "nexrad_level2"

    @property
    def source_uri(self) -> str:
        return f"s3://{self.s3_key}"

@dataclass(frozen=True, slots=True) 
class FailedScan:
    station: str
    source_uri: str | None
    stage: str
    message: str
    exception_type: str
    retriable: bool = True

@dataclass(frozen=True, slots=True)
class FetchResult:
    request: FetchRequest
    status: FetchStatus
    scans: tuple[DownloadedScan,...]
    failures: tuple[FailedScan,...]
    started_utc: datetime | None
    finished_utc: datetime | None



class S3FetchJob:
    def __init__(
        self,
        fetcher: S3Fetcher,
        request: FetchRequest,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> None:
        self._fetcher = fetcher
        self._request = request
        self._max_workers = max(1, int(max_workers))
        
        self._cancelled = Event()
        self._status = FetchStatus.PENDING
        self._downloaded: list[DownloadedScan] = []
        self._failures: list[FailedScan] = []

        self._started_utc: datetime| None = None #change when work begins
        self._finished_utc: datetime | None = None #change when work ends/cancels

    #initiate work using existing s3 filesystem opened when the app is started
    def run(self) -> FetchResult:
        if self._status is not FetchStatus.PENDING:
            raise RuntimeError(
                "This job has already been run."
            )
        self._started_utc = datetime.now(timezone.utc)

        if self._cancelled.is_set():
            self._status = FetchStatus.CANCELLED
            self._finished_utc = datetime.now(timezone.utc)
            return self.result()

        try:
            self._status = FetchStatus.DISCOVERING
            references = self.discover()

        except Exception as exc:
            self.record_failure(stage="discover", exc=exc)
            self._status = FetchStatus.FAILED
            self._finished_utc = datetime.now(timezone.utc)
            return self.result()
        
        if self._cancelled.is_set():
            self._status = FetchStatus.CANCELLED
            self._finished_utc = datetime.now(timezone.utc)
            return self.result()
        
        if not references:
            self._failures.append(
                FailedScan(
                    station = self._request.station,
                    source_uri = None,
                    stage = "discover",
                    message = "No matching scans were found.",
                    exception_type = "NoScansFound",
                    retriable = True
                )
            )

            self._status = FetchStatus.FAILED
            self._finished_utc = datetime.now(timezone.utc)
            return self.result()
        
        self._status = FetchStatus.DOWNLOADING
        if self._max_workers <= 1 or len(references) == 1:
            self._download_sequential(references)
        else:
            self._download_parallel(references)

        prune = getattr(self._fetcher, "prune_cache", None)
        if callable(prune):
            try:
                prune()
            except Exception:
                pass

        if self._status is not FetchStatus.CANCELLED:
            if self._downloaded and self._failures:
                self._status = FetchStatus.PARTIALLY_SUCCEEDED
            elif self._downloaded:
                self._status = FetchStatus.SUCCEEDED
            else:
                self._status = FetchStatus.FAILED
        
        self._finished_utc = datetime.now(timezone.utc)
        return self.result()



    def _download_sequential(self, references: list[ScanReference]) -> None:
        for reference in references:
            if self._cancelled.is_set():
                self._status = FetchStatus.CANCELLED
                break
            try:
                scan = self.download(reference)
                self._downloaded.append(scan)
            except Exception as exc:
                self.record_failure(
                    stage="download",
                    exc=exc,
                    reference=reference,
                )

    def _download_parallel(self, references: list[ScanReference]) -> None:
        worker_count = min(self._max_workers, len(references))
        results: dict[int, DownloadedScan] = {}
        with ThreadPoolExecutor(
            max_workers=worker_count,
            thread_name_prefix="nexrad-download",
        ) as executor:
            future_map = {
                executor.submit(self.download, reference): (index, reference)
                for index, reference in enumerate(references)
            }
            for future in as_completed(future_map):
                index, reference = future_map[future]
                if self._cancelled.is_set():
                    for pending in future_map:
                        pending.cancel()
                if future.cancelled():
                    continue
                try:
                    scan = future.result()
                except Exception as exc:
                    if self._cancelled.is_set():
                        continue
                    self.record_failure(
                        stage="download",
                        exc=exc,
                        reference=reference,
                    )
                else:
                    results[index] = scan

        for index in sorted(results):
            self._downloaded.append(results[index])
        if self._cancelled.is_set():
            self._status = FetchStatus.CANCELLED

    #cancel work
    def cancel(self) -> None:
        self._cancelled.set()
    #called when run completes
    def result(self) -> FetchResult:
        return FetchResult(
            request=self._request,
            status=self._status,
            scans=tuple(self._downloaded),
            failures=tuple(self._failures),
            started_utc=self._started_utc,
            finished_utc=self._finished_utc
        )

    #called by run() to search for individual scans
    def discover(self) -> list[ScanReference]:
        return self._fetcher.discover(self._request)
    #called by run if discover returns successfully, modifies self.scans when successful
    def download(
        self,
        reference: ScanReference
        ) -> DownloadedScan:
        return self._fetcher.download(reference)
    #called by download if failure occurs, modifies self.failures
    def record_failure(
        self,
        *,
        stage: str,
        exc: Exception,
        reference: ScanReference | None = None,
        retriable: bool = True
        ) -> None:
        self._failures.append(

            FailedScan(
                station=self._request.station,
                source_uri=(
                    reference.source_uri
                    if reference is not None
                    else None
                ),
                stage=stage,
                message=str(exc),
                exception_type=type(exc).__name__,
                retriable=retriable,
            )
        )
    

        
def utc_calendar_days(
    start_utc: datetime,
    end_utc: datetime,
) -> Iterator[date]:
    if end_utc <= start_utc:
        return
    current = start_utc.date()
    # Use the last instant inside the half-open range so an exact-midnight
    # end time does not trigger an unnecessary listing of the next day.
    final = (end_utc - timedelta(microseconds=1)).date()

    while current <= final:
        yield current
        current += timedelta(days=1)
    


#this is our actual API; S3Job is a single request, and the dataclasses are structured vehicles for our data & messages
class S3Fetcher:
    BUCKET = "unidata-nexrad-level2"


    @classmethod
    def _daily_prefix(
        cls,
        station: str,
        day: date,
    ) -> str:
        return (
            f"{cls.BUCKET}/"
            f"{day:%Y}/"
            f"{day:%m}/"
            f"{day:%d}/"
            f"{station}/"
        )

    @staticmethod
    def _parse_reference(key: str) -> ScanReference | None:
        #convert NEXRAD L2 S3 key into a ScanReference
        filename = key.rsplit("/", 1)[-1]

        match = NEXRAD_FILENAME_RE.fullmatch(filename)
        if match is None:
            return None
        
        station = match.group("station")

        timestamp_utc = datetime.strptime(
            match.group("date") + match.group("time"),
            "%Y%m%d%H%M%S",
        ).replace(tzinfo=timezone.utc)

        return ScanReference(
            station=station,
            timestamp_utc=timestamp_utc,
            s3_key=key
        )
        
    def __init__(
        self,
        cache_dir: Path,
        *,
        max_workers: int = DEFAULT_MAX_WORKERS,
        listing_cache_ttl: float = DEFAULT_LISTING_CACHE_TTL,
        cache_max_bytes: int = DEFAULT_CACHE_MAX_BYTES,
    ) -> None:
        self._cache_dir = cache_dir.expanduser().resolve()
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._max_workers = max(1, int(max_workers))
        self._listing_cache_ttl = max(0.0, float(listing_cache_ttl))
        self._cache_max_bytes = int(cache_max_bytes)
        self._listing_cache: dict[
            tuple[str, date],
            tuple[float, tuple[str, ...]],
        ] = {}
        self._listing_lock = Lock()

        #initiate filesystem
        self._fs = s3fs.S3FileSystem(
            anon=True,
            client_kwargs={"region_name": "us-east-1"},
            config_kwargs={
                "max_pool_connections": max(10, self._max_workers * 4),
                "retries": {
                    "max_attempts": DEFAULT_S3_MAX_ATTEMPTS,
                    "mode": "standard",
                },
            },
        )

    def _list_day_keys(self, station: str, day: date) -> tuple[str, ...]:
        cache_key = (station, day)
        if self._listing_cache_ttl > 0:
            now = time.monotonic()
            with self._listing_lock:
                cached = self._listing_cache.get(cache_key)
                if (
                    cached is not None
                    and now - cached[0] < self._listing_cache_ttl
                ):
                    return cached[1]

        prefix = self._daily_prefix(station, day)
        try:
            keys = tuple(self._fs.find(prefix))
        except FileNotFoundError:
            keys = ()

        if self._listing_cache_ttl > 0:
            with self._listing_lock:
                self._listing_cache[cache_key] = (time.monotonic(), keys)
        return keys

    #get a list of all calendar days between start_utc and end_utc (inclusive)
    #build s3 prefixes
    #call self._fs.find(prefix) for each prefix, and cache the resulting filenames
    #convert timestamps into utc-formatted datetime values
    #return the resulting references sorted by timestamp
    def discover(
        self,
        request: FetchRequest
    ) -> list[ScanReference]:
        days = list(utc_calendar_days(
            request.start_utc,
            request.end_utc,
        ))
        if not days:
            return []

        if len(days) == 1 or self._max_workers <= 1:
            day_keys = [
                self._list_day_keys(request.station, day)
                for day in days
            ]
        else:
            with ThreadPoolExecutor(
                max_workers=min(self._max_workers, len(days)),
                thread_name_prefix="nexrad-discover",
            ) as executor:
                futures = [
                    executor.submit(
                        self._list_day_keys,
                        request.station,
                        day,
                    )
                    for day in days
                ]
                day_keys = [future.result() for future in futures]

        references: list[ScanReference] = []
        for keys in day_keys:
            for key in keys:
                ref = self._parse_reference(key)

                if ref is None or ref.station != request.station:
                    continue

                if (
                    request.start_utc
                    <= ref.timestamp_utc
                    < request.end_utc
                ):
                    references.append(ref)

        return sorted(
            references,
            key = lambda ref: ref.timestamp_utc
        )


    def _local_path(
        self,
        reference: ScanReference
    ) -> Path:
        filename = reference.s3_key.rsplit("/", 1)[-1]
        return (
            self._cache_dir
            / reference.station
            / f"{reference.timestamp_utc:%Y}"
            / f"{reference.timestamp_utc:%m}"
            / f"{reference.timestamp_utc:%d}"
            / filename
        )
    @staticmethod
    def _meta_path(dest: Path) -> Path:
        return dest.with_name(f".{dest.name}.meta")

    def _read_cache_meta(self, dest: Path) -> dict | None:
        meta_path = self._meta_path(dest)
        try:
            payload = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return payload if isinstance(payload, dict) else None

    def _write_cache_meta(
        self,
        dest: Path,
        reference: ScanReference,
        byte_size: int,
    ) -> None:
        meta_path = self._meta_path(dest)
        temp_path = meta_path.with_name(f".{meta_path.name}.tmp")
        payload = {
            "size": byte_size,
            "s3_key": reference.s3_key,
            "station": reference.station,
            "timestamp_utc": reference.timestamp_utc.isoformat(),
        }
        try:
            temp_path.write_text(json.dumps(payload), encoding="utf-8")
            temp_path.replace(meta_path)
        except OSError:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _cached_scan(
        self,
        reference: ScanReference,
        dest: Path,
    ) -> DownloadedScan | None:
        try:
            stat = dest.stat()
        except OSError:
            return None
        if not dest.is_file() or stat.st_size <= 0:
            return None

        meta = self._read_cache_meta(dest)
        if meta is None:
            # Legacy cache entry: trust the completed non-empty file and
            # lazily create metadata without making a network request.
            self._write_cache_meta(dest, reference, stat.st_size)
        elif (
            meta.get("size") != stat.st_size
            or meta.get("s3_key") != reference.s3_key
        ):
            try:
                dest.unlink(missing_ok=True)
                self._meta_path(dest).unlink(missing_ok=True)
            except OSError:
                pass
            return None

        try:
            dest.touch(exist_ok=True)
        except OSError:
            pass

        return DownloadedScan(
            station=reference.station,
            timestamp_utc=reference.timestamp_utc,
            s3_key=reference.s3_key,
            local_path=dest,
            byte_size=stat.st_size,
        )

    def prune_cache(self, *, max_bytes: int | None = None) -> int:
        limit = self._cache_max_bytes if max_bytes is None else max_bytes
        if limit <= 0:
            return 0

        entries: list[tuple[float, Path, int]] = []
        total = 0
        for path in self._cache_dir.rglob("*"):
            if not path.is_file():
                continue
            try:
                relative = path.relative_to(self._cache_dir)
            except ValueError:
                continue
            if not relative.parts:
                continue
            if relative.parts[0] in ("maps", "rendered"):
                continue
            if any(part.startswith(".") for part in relative.parts):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append((stat.st_atime, path, stat.st_size))
            total += stat.st_size

        if total <= limit:
            return 0

        entries.sort(key=lambda item: item[0])
        removed = 0
        for _, path, size in entries:
            if total <= limit:
                break
            meta_path = self._meta_path(path)
            try:
                path.unlink()
            except OSError:
                continue
            removed += 1
            total -= size
            try:
                meta_path.unlink(missing_ok=True)
            except OSError:
                pass
        return removed

    #atomic cache write to a temporary file, then rename to the final path
    def download(
        self,
        reference: ScanReference
    ) -> DownloadedScan:
        dest = self._local_path(reference)
        dest.parent.mkdir(parents=True, exist_ok=True)

        cached = self._cached_scan(reference, dest)
        if cached is not None:
            return cached

        #cache miss -> download from s3 and create partial

        part = dest.with_name(f".{dest.name}.part")

        #remove pre-existing partial file if it exists
        part.unlink(missing_ok=True)

        try:
            with self._fs.open(reference.s3_key, "rb") as src:
                with part.open("wb") as target:
                    shutil.copyfileobj(
                        src,
                        target,
                        length=TRANSFER_CHUNK_SIZE,
                    )
            byte_size = part.stat().st_size

            if byte_size <= 0:
                raise RuntimeError(
                    f"Downloaded an empty s3 obj: {reference.source_uri}"
                )

            #promote to DownloadedScan and return only after copy validation succeded
            part.replace(dest)
            self._write_cache_meta(dest, reference, byte_size)

            return DownloadedScan(
                station=reference.station,
                timestamp_utc=reference.timestamp_utc,
                s3_key=reference.s3_key,
                local_path=dest,
                byte_size=byte_size
            )
        except Exception:
            part.unlink(missing_ok=True)
            raise
