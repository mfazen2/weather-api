from __future__ import annotations

from dataclasses import dataclass
from threading import Event, Lock, Thread
from typing import Any, Callable

from fetch import (
    FetchRequest,
    FetchResult,
    FetchStatus,
    S3FetchJob,
)


@dataclass(frozen=True, slots=True)
class FetchProgress:
    stage: str
    message: str
    completed: int = 0
    total: int = 0
    source_uri: str | None = None


ProgressCallback = Callable[[FetchProgress], None]
FinishedCallback = Callable[[FetchResult], None]
ErrorCallback = Callable[[BaseException], None]


class _ObservableFetchJob(S3FetchJob):
    """S3FetchJob variant that reports discovery/download progress."""

    def __init__(
        self,
        fetcher: Any,
        request: FetchRequest,
        on_progress: ProgressCallback | None,
    ) -> None:
        super().__init__(fetcher, request)
        self._on_progress = on_progress
        self._total = 0
        self._completed = 0

    def _report(
        self,
        stage: str,
        message: str,
        *,
        source_uri: str | None = None,
    ) -> None:
        if self._on_progress is None:
            return
        self._on_progress(
            FetchProgress(
                stage=stage,
                message=message,
                completed=self._completed,
                total=self._total,
                source_uri=source_uri,
            )
        )

    def discover(self):
        self._report(
            "discovering",
            f"Searching for {self._request.station} scans...",
        )
        references = super().discover()
        self._total = len(references)
        self._report(
            "discovered",
            f"Found {self._total} scan(s).",
        )
        return references

    def download(self, reference):
        self._report(
            "downloading",
            f"Downloading scan {self._completed + 1} of {self._total}...",
            source_uri=reference.source_uri,
        )
        try:
            scan = super().download(reference)
        except Exception:
            self._report(
                "download_failed",
                f"Failed to download {reference.source_uri}.",
                source_uri=reference.source_uri,
            )
            raise

        self._completed += 1
        self._report(
            "downloaded",
            f"Downloaded scan {self._completed} of {self._total}.",
            source_uri=reference.source_uri,
        )
        return scan


class FetchWorker:
    """Runs a fetch job on a background thread with progress and cancellation."""

    def __init__(
        self,
        fetcher: Any,
        request: FetchRequest | None = None,
        *,
        request_factory: Callable[[], FetchRequest] | None = None,
        on_progress: ProgressCallback | None = None,
        on_finished: FinishedCallback | None = None,
        on_error: ErrorCallback | None = None,
        job_factory: Callable[[Any, FetchRequest, ProgressCallback | None], S3FetchJob]
        | None = None,
    ) -> None:
        if (request is None) == (request_factory is None):
            raise ValueError(
                "Provide exactly one of request or request_factory."
            )

        self._fetcher = fetcher
        self._request = request
        self._request_factory = request_factory
        self._on_progress = on_progress
        self._on_finished = on_finished
        self._on_error = on_error
        self._job_factory = job_factory or _ObservableFetchJob

        self._lock = Lock()
        self._cancelled = Event()
        self._done = Event()
        self._thread: Thread | None = None
        self._job: S3FetchJob | None = None
        self._result: FetchResult | None = None
        self._error: BaseException | None = None
        self._started = False

    @property
    def done(self) -> bool:
        return self._done.is_set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    @property
    def result(self) -> FetchResult | None:
        return self._result

    @property
    def error(self) -> BaseException | None:
        return self._error

    @property
    def is_running(self) -> bool:
        with self._lock:
            thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._started:
                raise RuntimeError("This worker has already been started.")
            self._started = True
            self._thread = Thread(
                target=self._run,
                name="weather-api-fetch-worker",
                daemon=True,
            )
            thread = self._thread
        thread.start()

    def cancel(self) -> None:
        self._cancelled.set()
        with self._lock:
            job = self._job
        if job is not None:
            job.cancel()
        self._emit_progress(
            FetchProgress(stage="cancelling", message="Cancelling request...")
        )

    def wait(self, timeout: float | None = None) -> FetchResult | None:
        with self._lock:
            thread = self._thread
        if thread is None:
            raise RuntimeError("This worker has not been started.")
        thread.join(timeout)
        return self._result

    def _emit_progress(self, progress: FetchProgress) -> None:
        if self._on_progress is not None:
            self._on_progress(progress)

    def _run(self) -> None:
        try:
            if self._request_factory is not None:
                self._emit_progress(
                    FetchProgress(
                        stage="resolving",
                        message="Resolving ZIP code to nearest radar...",
                    )
                )
                request = self._request_factory()
            else:
                assert self._request is not None
                request = self._request

            job = self._job_factory(self._fetcher, request, self._on_progress)
            with self._lock:
                self._job = job
            if self._cancelled.is_set():
                job.cancel()

            result = job.run()
            self._result = result

            if self._on_finished is not None:
                self._on_finished(result)
        except BaseException as exc:
            self._error = exc
            if self._on_error is not None:
                self._on_error(exc)
        finally:
            self._done.set()
