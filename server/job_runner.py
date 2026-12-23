from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from .agency_reviewer import AgencyReviewFailure, review_agency_assignments
from .job_models import JobPhotoResult, JobProgress, JobResult
from .job_store import JobStore
from .photo_metadata_adapter import (
    LocationLookupError,
    MissingGpsError,
    UnreadablePreviewError,
    generate_metadata_for_image,
    receive_landmark_lists,
)
from .structured_model import ModelTimeoutError, StructuredModelError


# Failures that suggest a service is down; several in a row stop the job.
OUTAGE_ERRORS = (ModelTimeoutError, LocationLookupError)
# Failures that belong to one photo; the job continues with the rest.
PHOTO_ERRORS = (
    *OUTAGE_ERRORS,
    StructuredModelError,
    MissingGpsError,
    UnreadablePreviewError,
)
MAX_CONSECUTIVE_OUTAGE_FAILURES = 3


def _reason(exc: Exception) -> str:
    """One line of bounded length for the job's error list."""
    return " ".join(str(exc).split())[:500] or type(exc).__name__


class JobRunner:
    def __init__(
        self,
        store: JobStore,
        max_workers: int,
        logger: logging.Logger,
    ) -> None:
        self.store = store
        self.logger = logger
        self.executor = ThreadPoolExecutor(
            max_workers=max(1, max_workers), thread_name_prefix="metadata-job"
        )
        self._active: set[str] = set()
        self._lock = Lock()

    def queue(self, job_id: str) -> dict[str, object]:
        self.store.require_complete_upload(job_id)
        status = self.store.get_status(job_id)
        if status.get("status") == "completed":
            return {"job_id": job_id, "status": "completed", "already_running": False}
        with self._lock:
            if job_id in self._active:
                return {"job_id": job_id, "status": "running", "already_running": True}
            self._active.add(job_id)

        request = self.store.get_request(job_id)
        checkpoint = self.store.load_checkpoint(job_id)
        progress = JobProgress(
            stage="queued",
            processed_photos=len(checkpoint),
            total_photos=len(request.photos),
        )
        try:
            self.store.set_status(job_id, "running", progress, errors=[])
            self.executor.submit(self._run, job_id)
        except Exception as exc:
            with self._lock:
                self._active.discard(job_id)
            self.store.set_status(
                job_id, "failed", progress, errors=[str(exc)], resumable=True
            )
            raise
        return {
            "job_id": job_id,
            "status": "running",
            "already_running": False,
            "resumed": status.get("status") in {"failed", "interrupted"},
        }

    def _run(self, job_id: str) -> None:
        try:
            self.process(job_id)
        except Exception as exc:
            self.logger.exception("job_failed job_id=%s", job_id)
            try:
                status = self.store.get_status(job_id)
                self.store.set_status(
                    job_id,
                    "failed",
                    JobProgress.model_validate(status.get("progress", {})),
                    errors=[str(exc)],
                    resumable=True,
                )
            except Exception:
                self.logger.exception("job_failure_status_write_failed job_id=%s", job_id)
        finally:
            with self._lock:
                self._active.discard(job_id)

    def process(self, job_id: str) -> None:
        request = self.store.get_request(job_id)
        completed = self.store.load_checkpoint(job_id)
        total = len(request.photos)
        pending = [photo for photo in request.photos if photo.photo_id not in completed]
        failures: list[str] = []
        consecutive_outages = 0
        for index, photo in enumerate(pending):

            def record_failure(event: dict, photo_id: str = photo.photo_id) -> None:
                self.store.save_model_failure(
                    job_id, {**event, "task": f"{event['task']}/{photo_id}"}
                )

            def save_landmarks(lists: dict, photo_id: str = photo.photo_id) -> None:
                try:
                    self.store.save_landmarks(job_id, photo_id, lists)
                except Exception as exc:
                    # Only a record: the photo goes on without it.
                    self.logger.warning(
                        "job_landmarks_write_failed job_id=%s photo_id=%s error=%s",
                        job_id,
                        photo_id,
                        type(exc).__name__,
                    )

            try:
                self.store.set_status(
                    job_id,
                    "running",
                    JobProgress(
                        stage="generating",
                        processed_photos=len(completed),
                        total_photos=total,
                        current_photo_id=photo.photo_id,
                    ),
                    errors=list(failures),
                )
                with receive_landmark_lists(save_landmarks):
                    metadata = generate_metadata_for_image(
                        str(self.store.preview_path(job_id, photo.photo_id)),
                        photo.original_filename,
                        diagnostics=record_failure,
                    )
                result = JobPhotoResult(photo_id=photo.photo_id, **metadata)
                self.store.save_checkpoint(job_id, result)
                completed[photo.photo_id] = result
                consecutive_outages = 0
            except PHOTO_ERRORS as exc:
                self.logger.warning(
                    "job_photo_failed job_id=%s photo_id=%s error=%s",
                    job_id,
                    photo.photo_id,
                    type(exc).__name__,
                )
                failures.append(f"{photo.original_filename}: {_reason(exc)}")
                if isinstance(exc, OUTAGE_ERRORS):
                    consecutive_outages += 1
                else:
                    consecutive_outages = 0
                if consecutive_outages >= MAX_CONSECUTIVE_OUTAGE_FAILURES:
                    # Listed first so that a shortened error list still shows it.
                    notice = (
                        f"Stopped after {MAX_CONSECUTIVE_OUTAGE_FAILURES} consecutive "
                        "photos failed by model timeout or location lookup. "
                        f"Photos not attempted: {len(pending) - index - 1}"
                    )
                    self._fail(
                        job_id, "generating", len(completed), total, [notice, *failures]
                    )
                    return
            except Exception as exc:
                self.logger.exception(
                    "job_failed job_id=%s photo_id=%s", job_id, photo.photo_id
                )
                failures.append(f"{photo.original_filename}: {_reason(exc)}")
                self._fail(job_id, "generating", len(completed), total, failures)
                return

        if failures:
            # Agency review compares the whole set, so it waits for every photo.
            self._fail(job_id, "generating", len(completed), total, failures)
            return

        ordered = [completed[photo.photo_id] for photo in request.photos]
        self.store.set_status(
            job_id,
            "running",
            JobProgress(
                stage="reviewing_agencies",
                processed_photos=0,
                total_photos=total,
            ),
            errors=[],
        )

        def report_review_progress(processed: int, photo_id: str | None) -> None:
            self.store.set_status(
                job_id,
                "running",
                JobProgress(
                    stage="reviewing_agencies",
                    processed_photos=processed,
                    total_photos=total,
                    current_photo_id=photo_id,
                ),
                errors=[],
            )

        try:
            ordered = review_agency_assignments(
                results=ordered,
                preview_paths={
                    photo.photo_id: self.store.preview_path(job_id, photo.photo_id)
                    for photo in request.photos
                },
                checkpoint=self.store.load_agency_review(job_id),
                save_checkpoint=lambda review: self.store.save_agency_review(job_id, review),
                progress=report_review_progress,
                diagnostics=lambda event: self.store.save_model_failure(job_id, event),
            )
        except AgencyReviewFailure as exc:
            self.logger.exception("job_failed job_id=%s stage=agency_review", job_id)
            filenames = {
                photo.photo_id: photo.original_filename for photo in request.photos
            }
            progress = JobProgress.model_validate(
                self.store.get_status(job_id).get("progress", {})
            )
            self.store.set_status(
                job_id,
                "failed",
                progress,
                errors=[
                    f"{filenames[photo_id]}: {exc.reason}" for photo_id in exc.photo_ids
                ],
                resumable=True,
            )
            return
        self.store.save_result(JobResult(job_id=job_id, results=ordered))
        self.store.set_status(
            job_id,
            "completed",
            JobProgress(
                stage="completed", processed_photos=total, total_photos=total
            ),
            errors=[],
            resumable=False,
        )
        self.logger.info("job_completed job_id=%s photos=%s", job_id, total)

    def _fail(
        self, job_id: str, stage: str, processed: int, total: int, errors: list[str]
    ) -> None:
        self.store.set_status(
            job_id,
            "failed",
            JobProgress(stage=stage, processed_photos=processed, total_photos=total),
            errors=errors,
            resumable=True,
        )
