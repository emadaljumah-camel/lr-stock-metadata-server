# Server configuration and API

Start with the [root setup guide](../README.md#setup). This document explains
the implementation-facing configuration and endpoints.

## Configuration

[config.py](config.py) reads `LR_METADATA_CONFIG` or the default
`config.yaml` at import/startup. This local file is ignored; create it from
[config.example.yaml](config.example.yaml) on first setup, or use a machine-private
file outside the repository selected with `LR_METADATA_CONFIG`.
There is no automatic `.env` loader here; set environment variables in the
launching process. Never overwrite an existing private configuration. The
example is not automatically loaded.

**Precedence: nonempty YAML value, then supported environment variable, then
built-in default.** Boolean false and numeric values in YAML are real settings,
not invitations to fall back to the environment. Restart after edits.

| Setting | Example configuration / behavior |
|---|---|
| `server.host` / `server.port` | localhost / 8003; built-in fallback without config is 127.0.0.1 / 8008 |
| `server.jobs_dir` | `_jobs`; relative storage paths resolve from process working directory |
| `server.max_job_workers` | 1; use one Uvicorn process with this filesystem store |
| `server.job_retention_days` | 7; days a completed job is kept before [permanent deletion](#removal-of-old-jobs); 0 keeps every job |
| `models.lm_studio_base_url` | `http://localhost:1234/v1` |
| `models.hybrid_local_model` | Exact loaded image-capable model ID; template value is an example, not a compatibility guarantee |
| `models.request_timeout_seconds` | 180; wait for one per-photo reply |
| `metadata.agency_review.request_timeout_seconds` | 900; wait for each agency-review reply |
| `models.allow_cloud_fallback` | false |
| `models.fallback_provider` | gemini or openai |
| Provider API keys | Keep YAML cloud keys blank and use `GEMINI_API_KEY` or `OPENAI_API_KEY` |
| `metadata.agency_review` | Comparative sequence-review settings |
| `geocoding` | Nominatim reverse lookup and Wikipedia nearby lookup |

Both timeouts are YAML only and must be positive finite numbers; anything else
is rejected before a request is sent. Connecting has a separate 5-second limit,
and the client makes no automatic retries.

No temperature or output limit is sent to LM Studio. **Set temperature in LM
Studio.** Retired temperature and token settings left in a private file are
ignored.

The launcher reads selected host/port and starts `server.main:app` from the
repository root. It expects the repository `.venv`. For a different server
command, pass the desired bind settings explicitly and preserve the selected
configuration environment.

## Processing and routing

1. Read the preview and extract GPS/capture date from embedded metadata.
   An unreadable preview or missing GPS fails that photo before inference.
2. Look up the location, then request metadata through the configured local
   model with a strict JSON schema. A failed lookup fails the photo (see
   [failure handling](#jobs-persistence-and-failure-handling)). Configured cloud fallback is attempted when the local path fails or
   is unavailable; if it also fails, the local failure is reported.
3. Validate/normalize generated metadata and determine editorial/commercial
   classification and preliminary destination. The result's `reason` records
   the model name the server reported; `agency_review.json` lists the reported
   names in its `summary`.
4. Persist each completed photo result in a job checkpoint.
5. If enabled, review related photos comparatively for technical merit,
   Getty suitability, and duplicate/sequence diversity.
6. Save final ordered results after required review finishes.

The review preserves the initial editorial/commercial classification while
adjusting agency destination. Thresholds, overlapping review windows, retries,
and commercial recovery are in [agency_reviewer.py](agency_reviewer.py).
Getty ratio targets do not guarantee a fixed count or agency acceptance.

Nominatim and Wikipedia lookups can transmit GPS independently of cloud AI
fallback. The pipeline is not offline merely because fallback is disabled.

## API reference

Declared route paths in [main.py](main.py):

| Method | Route | Purpose |
|---|---|---|
| GET | `/health` | `{"status":"ok"}` process availability |
| POST | `/jobs` | Create/reuse durable manifest with unique photo IDs; each photo has only `photo_id` and `original_filename` |
| GET | `/jobs/{job_id}/uploads` | List acknowledged photo previews |
| POST | `/jobs/{job_id}/photos/{photo_id}/preview` | JSON `image_base64` preview |
| POST | `/jobs/{job_id}/photos/{photo_id}/preview/binary` | JPEG bytes with `Content-Type: image/jpeg` |
| POST | `/jobs/{job_id}/run` | Queue/resume complete uploads |
| GET | `/jobs/{job_id}/status` | Progress and state |
| GET | `/jobs/{job_id}/result` | Completed result, or current status if incomplete |
| DELETE | `/jobs/{job_id}` | Delete stored job artifacts; running jobs are refused |

All metadata generation goes through jobs. Model, LM Studio URL, agency style,
and routing thresholds come from configuration only; requests cannot override
them. Plug-in version 1.4.0 is the matching client; manifests containing
`context` are rejected.

There is no running-job cancellation route. Deletion is not rollback.
Request/response structures are in [models.py](models.py) and
[job_models.py](job_models.py); do not invent extra required fields from prose.

The app declares `root_path="/metadata"` for proxy deployment metadata. A direct
local client uses `http://localhost:8003` and the routes above. A proxy base URL
such as `http://localhost:8080/metadata` must strip its prefix when forwarding
requests to this service. Do not add the prefix to direct localhost calls.

## Jobs, persistence, and failure handling

[JobStore](job_store.py) persists manifests, uploaded JPEGs, upload hashes,
photo checkpoints, review checkpoints, model-failure diagnostics, status, and
final results. Files use temporary writes and atomic replacement individually.
[JobRunner](job_runner.py) tracks active execution in process memory and resumes
from persisted checkpoints after explicit requeueing. Startup marks previously
running jobs interrupted.

| Model request outcome | Behavior |
|---|---|
| Timeout | One request only; no retry |
| Invalid, empty, incomplete or schema-breaking reply | Corrective retry, up to 3 attempts for a photo (`model_max_attempts` for agency review) |
| Server unreachable, HTTP error, invalid configuration | Job stops at once |

| Location lookup outcome (Nominatim or Wikipedia) | Behavior |
|---|---|
| Timeout, connection error, HTTP 5xx or unusable reply | One more attempt after 2 seconds, then the photo fails |
| HTTP 4xx, including 429 | No retry; the photo fails |
| Valid reply without an address or nearby places | Processing continues |

Only successful lookups are remembered (in memory, until restart). A failed
lookup sends no model or cloud request for that photo. The error names the
service and reason, without coordinates or URLs.

A model timeout, a reply that stays invalid, a failed location lookup, missing
GPS or an unreadable preview belongs to one photo: the job continues and saves
the others. If any photo failed, agency review doesn't run and the job ends
`failed` and resumable, with one `filename: reason` error per photo. After 3
consecutive photos fail by model timeout or location lookup, the job stops and
reports how many photos were not attempted. Any other error stops the job at
once and names the photo being processed. Resume processes only photos without
a saved result, then runs agency review.

An agency-review timeout ends the job resumable and names the stage and photos.
Completed batches stay saved. A batch is split only for an invalid reply.
Failed requests, including timeouts, are saved to the job's diagnostics.

A reused client ID with identical inputs reuses the job; changed input
conflicts. Upload hashes detect conflicting bytes. Completed jobs return their
existing completion state instead of regenerating on another run request.

Use one Uvicorn process; this is not a distributed queue. A filesystem job ID
is not an authentication secret. Failed operations can leave retained inputs
and diagnostic data.

### Removal of old jobs

At startup, after interrupted jobs are marked, and after each job completes, the
server **permanently deletes** jobs whose status is `completed` and whose
`updated_at` is more than `server.job_retention_days` old. This removes the
previews and results, so results not applied within the period can be lost.
Cleanup runs in the background and takes the store lock for one job at a time.

Never deleted automatically: unfinished, failed, interrupted, running or
unreadable jobs, loose files, links, and folders whose names aren't job IDs.

The setting is a whole number and is read from YAML only: 7 when absent or
empty, 0 to turn deletion off. Any other value, including a quoted number, logs
an error and deletes nothing. Logs hold counts, job IDs and error types. A
failed deletion doesn't stop the others; it can leave a partly deleted folder,
which may need removing by hand.

## Tests

From the repository root:

```powershell
.\.venv\Scripts\python.exe -m unittest server.test_async_jobs server.test_agency_reviewer server.test_photo_metadata_adapter server.test_job_reliability server.test_location_lookup server.test_job_retention -q
```

See [architecture](../docs/ARCHITECTURE.md) and [security](../SECURITY.md).
