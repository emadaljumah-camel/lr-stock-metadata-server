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
| `models.lm_studio_base_url` | `http://localhost:1234/v1` |
| `models.hybrid_local_model` | Exact loaded image-capable model ID; template value is an example, not a compatibility guarantee |
| `models.request_timeout_seconds` | 180; wait for one per-photo reply |
| `metadata.agency_review.request_timeout_seconds` | 900; wait for each agency-review reply |
| `models.allow_cloud_fallback` | false |
| `models.fallback_provider` | gemini or openai |
| Provider API keys | Keep YAML cloud keys blank and use `GEMINI_API_KEY` or `OPENAI_API_KEY` |
| `metadata.agency_review` | Comparative sequence-review settings |
| `metadata.agency_review.balance` | [Variety and balance limits](#variety-and-balance) at Getty |
| `geocoding` | Nominatim reverse lookup and Wikipedia [nearby lookup](#landmark-names) |
| `geocoding.wikipedia_radius_meters` | 10000; 10 to 10000 |
| `geocoding.wikipedia_limit` | 10 nearest places; 1 to 50 |
| `geocoding.wikipedia_known_limit` | 30 best-known places besides the nearest; 0 to 50, 0 sends only the nearest |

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
   Getty suitability, duplicate/sequence diversity, and
   [variety and balance](#variety-and-balance).
6. Save final ordered results after required review finishes.

The review preserves the initial editorial/commercial classification while
adjusting agency destination. Thresholds, overlapping review windows, retries,
and commercial recovery are in [agency_reviewer.py](agency_reviewer.py).
No limit guarantees a fixed Getty count or agency acceptance.

### Variety and balance

The agency review runs in this order. Steps 4 to 6 only remove photos from
Getty, so **a shoot can end below the minimum share**. That is intended.

1. **Group review** of neighbouring photos.
2. **Second look** at commercial near misses.
3. **Place-view pick**, for each shoot of 8 or more. It chooses the photos that
   show the place best, including ones already at Getty: 1 per shoot, 2 for 40
   or more, and more only to reach 10% Getty. Candidates need the minimum
   technical score. A shoot with up to 100 candidates takes one model request.
   One with more than 100 candidates is picked in groups of at most 100, then
   once more from the groups' picks.
4. **Duplicate check.** One overview request proposes groups; each group is then
   divided by [period](#periods), so photos of different periods are never
   duplicates of each other. Each part of 2 or more is confirmed on full images,
   and keeps one photo, or a second that is clearly different. No confirmation
   request holds more than 30 photos: a larger part is confirmed in pieces, then
   the photos kept are confirmed once more together. A piece judged unrelated
   keeps all its photos. A place view can lose here.
5. **Location limit**, every shoot: at most 3 Getty photos within 300 m **in the
   same period**. Place views with priority go first, then higher Getty score,
   technical score and job order.
6. **Maximum share**, shoots of 8 or more: at most 30% (rounded up) at Getty.
   The lowest move first; place views with priority stay.

Priority goes to the best place view of each location in the whole job, by Getty
score, technical score and job order. It is decided after the duplicate check:
a view within 300 m of one that already has priority gets none, and competes
like any other Getty photo. With the location limit off, every place view has
priority, as does one without a position.

A shoot is a run of photos in one job with no gap over 60 minutes and no step
over 5 km, using position and capture time read from the previews. If any photo
has no capture time, the job's photo order is used and only distance splits. A
photo without a readable position isn't counted by the location limit. The
limits know only the current job.

#### Periods

Each shoot is divided into periods of 10 minutes, counted from its earliest
capture: a photo taken exactly 10 minutes after the first is in the second
period. A shoot with any capture time missing is one period.

Because the location limit and the duplicate check work per period, **a long
stay with changing light can send more photos from one place**.

Settings are under `metadata.agency_review.balance` (YAML only; an unusable
value gives the default):

| Setting | Default | Off |
|---|---|---|
| `minimum_shoot_size` | 8 | |
| `maximum_getty_ratio` | 0.30 | 1.0 |
| `minimum_getty_ratio` | 0.10 | 0 |
| `place_views` | 1 | 0 |
| `place_views_large_shoot` | 2 | 0 |
| `large_shoot_size` | 40 | |
| `maximum_per_location` | 3 | 0 |
| `location_radius_meters` | 300 | |
| `period_minutes` | 10 | 0 (the whole job is one period) |

Turning off place views for a shoot size also turns off the minimum for it. The
former `target_getty_ratio` setting is ignored.

A photo moved by steps 3, 5 or 6 says so in its `reason`, for example
`balance:location_limit moved out`. The `summary` in `agency_review.json` counts
these moves in `balance_moves`, and reports `shoots` and
`photos_without_position`. A failed or invalid pick follows the usual
[failure handling](#jobs-persistence-and-failure-handling): the job ends
resumable and no routing changes. A review interrupted under an older server
version starts again; finished photo metadata is kept.

Nominatim and Wikipedia lookups can transmit GPS independently of cloud AI
fallback. The pipeline is not offline merely because fallback is disabled.

### Landmark names

For each place the server sends Wikipedia one request: up to 500 articles
around the position, **rounded to 3 decimals** (about 100 m), so photos taken
close together share it. In dense cities 500 articles reach only a few
kilometres. If Wikipedia answers in parts, only the first part is used. The
address lookup at Nominatim keeps the exact position.

The model gets two lists, each place with its name, distance and Wikipedia's
short description:

- the **nearest** places, unfiltered (`wikipedia_limit`);
- the **best known** of the others (`wikipedia_known_limit`): places that can
  be seen, longest article first.

No name is listed twice. "Can be seen" is decided from the article's coordinate
type and whole words at the start of its short description; the word lists are
at the top of [photo_metadata_adapter.py](photo_metadata_adapter.py). An article
with neither isn't a best-known place. The lists don't catch every landmark. The
model is told to use a name only for a place that is clearly visible.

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
them. Plug-in version 1.5.0 is the matching client; manifests containing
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
final results. `landmarks.json` records, per photo ID, the two landmark lists
sent to the model; a resumed photo replaces its entry, failing to write it
doesn't fail the photo, no route returns it and it is deleted with the job.
Files use temporary writes and atomic replacement individually.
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
| HTTP 429 from Wikipedia | Waits as long as `Retry-After` asks (5 seconds if missing or unreadable), then tries again; at most 3 requests in all. A wait over 30 seconds fails the photo at once |
| HTTP 429 from Nominatim, any other HTTP 4xx | No retry; the photo fails |
| Valid reply without an address or nearby places | Processing continues |

A request waits 8 seconds for Nominatim and 20 seconds for Wikipedia.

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

The server doesn't delete jobs by itself. Finished jobs stay, with their
previews and results, until they are deleted with `DELETE /jobs/{job_id}` or by
a separate cleanup you set up; without one they use more and more disk space.
Deletion is permanent, so results removed before they are applied are lost.

A job whose folder is removed while the server runs is answered as an unknown
job (404). A cleanup should remove only finished jobs. The retired
`server.job_retention_days` setting is ignored.

## Tests

From the repository root:

```powershell
.\.venv\Scripts\python.exe -m unittest server.test_async_jobs server.test_agency_reviewer server.test_photo_metadata_adapter server.test_job_reliability server.test_location_lookup server.test_agency_balance -q
```

See [architecture](../docs/ARCHITECTURE.md) and [security](../SECURITY.md).
