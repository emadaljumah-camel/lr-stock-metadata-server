from __future__ import annotations

import logging
from threading import Thread

from fastapi import Body, FastAPI, Header, HTTPException

from .config import JOB_RETENTION_DAYS, JOBS_DIR, MAX_JOB_WORKERS
from .job_models import CreateJobRequest, PreviewUploadRequest
from .job_runner import JobRunner
from .job_store import JobConflictError, JobStore, PreviewConflictError


app = FastAPI(
    title="Lightroom Stock Metadata Server",
    version="1.4.0",
    root_path="/metadata",
)

LOGGER = logging.getLogger("lr-stock-metadata")
JOB_STORE = JobStore(JOBS_DIR)


def delete_old_jobs() -> None:
    if JOB_RETENTION_DAYS is None:
        LOGGER.error(
            "job_cleanup_skipped server.job_retention_days must be a whole number, 0 or more"
        )
        return
    try:
        deleted, failed = JOB_STORE.delete_expired_jobs(JOB_RETENTION_DAYS)
    except OSError as exc:
        LOGGER.error("job_cleanup_failed error=%s", type(exc).__name__)
        return
    for job_id, error in failed.items():
        LOGGER.warning("job_cleanup_delete_failed job_id=%s error=%s", job_id, error)
    if deleted or failed:
        LOGGER.info(
            "job_cleanup deleted=%s failed=%s deleted_job_ids=%s",
            len(deleted),
            len(failed),
            ",".join(deleted),
        )


def start_job_cleanup() -> Thread:
    """Run the cleanup aside, so that neither startup nor the job worker waits."""
    # Not a daemon: stopping the server doesn't cut a folder deletion in half.
    thread = Thread(target=delete_old_jobs, name="job-cleanup")
    thread.start()
    return thread


JOB_RUNNER = JobRunner(JOB_STORE, MAX_JOB_WORKERS, LOGGER, on_completed=start_job_cleanup)


@app.on_event("startup")
def recover_interrupted_jobs() -> None:
    for job_id in JOB_STORE.mark_running_jobs_interrupted():
        LOGGER.warning("job_interrupted_after_restart job_id=%s", job_id)
    start_job_cleanup()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _require_job(job_id: str) -> None:
    try:
        exists = JOB_STORE.exists(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Unknown job") from exc
    if not exists:
        raise HTTPException(status_code=404, detail="Unknown job")


@app.post("/jobs")
def create_job(request: CreateJobRequest) -> dict[str, object]:
    try:
        job_id, reused = JOB_STORE.create_job(request)
    except (JobConflictError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "job_id": job_id,
        "status": JOB_STORE.get_status(job_id)["status"],
        "reused": reused,
    }


@app.post("/jobs/{job_id}/photos/{photo_id}/preview")
def upload_job_preview(
    job_id: str, photo_id: str, request: PreviewUploadRequest
) -> dict[str, object]:
    _require_job(job_id)
    try:
        digest, reused = JOB_STORE.save_preview(
            job_id, photo_id, request.image_base64
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Unknown photo_id for this job") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PreviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"job_id": job_id, "photo_id": photo_id, "sha256": digest, "reused": reused}


@app.post("/jobs/{job_id}/photos/{photo_id}/preview/binary")
def upload_binary_job_preview(
    job_id: str,
    photo_id: str,
    data: bytes = Body(media_type="image/jpeg"),
    content_type: str | None = Header(default=None),
) -> dict[str, object]:
    _require_job(job_id)
    if (content_type or "").split(";", 1)[0].strip().lower() != "image/jpeg":
        raise HTTPException(
            status_code=415, detail="Preview Content-Type must be image/jpeg"
        )
    try:
        digest, reused = JOB_STORE.save_preview_bytes(job_id, photo_id, data)
    except KeyError as exc:
        raise HTTPException(
            status_code=404, detail="Unknown photo_id for this job"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PreviewConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"job_id": job_id, "photo_id": photo_id, "sha256": digest, "reused": reused}


@app.get("/jobs/{job_id}/uploads")
def uploaded_job_photos(job_id: str) -> dict[str, object]:
    _require_job(job_id)
    return {"job_id": job_id, "uploaded_photo_ids": JOB_STORE.uploaded_photo_ids(job_id)}


@app.post("/jobs/{job_id}/run")
def run_job(job_id: str) -> dict[str, object]:
    _require_job(job_id)
    try:
        return JOB_RUNNER.queue(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/jobs/{job_id}/status")
def job_status(job_id: str) -> dict[str, object]:
    _require_job(job_id)
    return JOB_STORE.get_status(job_id)


@app.get("/jobs/{job_id}/result")
def job_result(job_id: str) -> dict[str, object]:
    _require_job(job_id)
    status = JOB_STORE.get_status(job_id)
    if status.get("status") != "completed":
        return status
    try:
        return JOB_STORE.load_result(job_id).model_dump(mode="json")
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail="Stored result is invalid") from exc


@app.delete("/jobs/{job_id}")
def delete_job(job_id: str) -> dict[str, object]:
    try:
        return JOB_STORE.delete_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Unknown job") from exc
    except JobConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
