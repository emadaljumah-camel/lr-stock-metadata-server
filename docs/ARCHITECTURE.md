# Architecture, design, and workflow

This describes the current implementation, not a proposed redesign. Start with
the [setup and walkthrough](../README.md#setup) for ordinary use.

## Components

```mermaid
flowchart LR
    U[User selects photos] --> L[Lightroom plug-in]
    L <--> F[Local job folder and active pointer]
    L -->|Manifest and binary JPEGs| A[FastAPI routes]
    A --> R[Background job runner]
    R <--> J[Filesystem job store]
    R --> P[Metadata adapter]
    P --> M[Local vision model]
    P --> C[Optional Gemini or OpenAI fallback]
    P --> G[Nominatim and Wikipedia lookups]
    R --> V[Comparative agency reviewer]
    V <--> J
    A -->|Completed metadata| L
    L --> K[Lightroom catalog writes]
```

| Component | Implementation |
|---|---|
| Submission | [GenerateStockMetadata.lua](../lightroom-plugin/LRStockMetadata.lrplugin/GenerateStockMetadata.lua): overwrite choice, photo selection, GPS check, preview export, manifest, and queueing |
| Transport/state | [JobClient.lua](../lightroom-plugin/LRStockMetadata.lrplugin/JobClient.lua) and [JobState.lua](../lightroom-plugin/LRStockMetadata.lrplugin/JobState.lua): upload acknowledgment and local recovery files |
| Review/application | [CheckJobStatus.lua](../lightroom-plugin/LRStockMetadata.lrplugin/CheckJobStatus.lua): status/recovery, cached results, catalog checks, and metadata writes |
| API | [main.py](../server/main.py): health, durable jobs, uploads, status/results, and deletion |
| Persistence/execution | [job_store.py](../server/job_store.py) and [job_runner.py](../server/job_runner.py) |
| Metadata generation | [photo_metadata_adapter.py](../server/photo_metadata_adapter.py): preview EXIF, location lookup, local inference/cloud fallback, normalized metadata |
| Agency review | [agency_reviewer.py](../server/agency_reviewer.py): sequence windows, quality/merit, place views, diversity, review/recovery checkpoints. [agency_balance.py](../server/agency_balance.py): shoots, location limit, maximum share and their settings |
| Model validation | [structured_model.py](../server/structured_model.py), [models.py](../server/models.py), and [job_models.py](../server/job_models.py) |

There is no learning database or model-training component. Durable server
storage is filesystem-based. Lightroom owns catalog changes; the server and
model do not write the catalog directly.

LM Studio owns sampling: requests carry a strict JSON schema and no temperature
or output limit. Each request has a configured timeout, a 5-second connection
limit and no automatic retries. Only invalid replies are retried. See
[jobs and failure handling](../server/README.md#jobs-persistence-and-failure-handling).

## Design: recommendation, validation, application

Models generate text and classification/quality judgments. Server code parses
responses, validates typed structures, normalizes fields, and enforces routing
rules. Comparative review can change agency destination without changing the
initial editorial/commercial classification. This is not a guarantee of factual
accuracy, legal release status, or acceptance by a stock agency.

The plug-in verifies downloaded job/photo membership and expected metadata
types, resolves photos in the submitting catalog, then writes title, caption,
keywords, and Instructions. It does not have AutoDevelop-AI's per-photo editing
confirmation or stale-Develop-state check. A completed check command can apply
results directly. The overwrite/skip decision is taken during submission.

### Workflow

```mermaid
flowchart TD
    S[Select photos and overwrite policy] --> K[Check GPS on every photo to submit]
    K --> E[Export JPEG previews with EXIF]
    E --> F[Save local manifest and active job]
    F --> U[Create job and upload missing previews]
    U --> Q[Queue background processing]
    Q --> G[Read GPS and date from preview]
    G --> M[Generate and validate photo metadata]
    M --> P[Checkpoint each completed photo]
    P --> R[Optional comparative agency review]
    R --> D[Persist final result]
    D --> C[User runs Check Job Status and Apply Results]
    C --> V[Download cache and validate result]
    V --> A[Apply in catalog batches of 25]
    A --> J[Save job-level applied flag]
```

This shows the successful path. Export, missing GPS, inference, review, network,
validation, catalog access, and persistence failures can interrupt it.
The server can complete while the Lightroom computer is disconnected only
after it has acknowledged the queued submission; the server/model still run.

### Agency review order

```mermaid
flowchart TD
    G[1. Group review] --> C[2. Second look at commercial near misses]
    C --> P[3. Place-view pick per shoot of 8 or more]
    P --> D[4. Duplicate check, per 10-minute period]
    D --> L[5. At most 3 per location and period]
    L --> M[6. At most 30 percent per shoot of 8 or more]
```

Models decide steps 1 to 4; code applies steps 5 and 6. In step 4 code divides
each proposed group by period and keeps every confirmation request to 30 photos
or fewer. Steps 4 to 6 only remove photos from Getty, so a shoot can end under
the 10% minimum that the pick aims for. A long stay with changing light can send
more photos from one place. Positions and capture times come from the previews, so the job
contract and plug-in are unchanged. See
[variety and balance](../server/README.md#variety-and-balance).

### Image and location behavior

The plug-in exports JPEGs into a 1200-by-1200 bounding box at quality 0.80,
requests all embedded metadata, and explicitly keeps location metadata.
The plug-in checks catalog GPS before export. Generation also extracts GPS from
preview EXIF and raises an error if it is missing. A job carries no other photo
context: only photo IDs, filenames, and previews.
Capture date is extracted for description context, so accurate EXIF matters.

Nominatim reverse lookup and Wikipedia geosearch provide location candidates.
Wikipedia is asked once per position rounded to 3 decimals; the model gets the
nearest places and the best-known visible ones, described in
[landmark names](../server/README.md#landmark-names).
A lookup that fails is retried once unless it is an HTTP 4xx (Wikipedia's 429 is
waited out, up to 3 requests), is never remembered, and then fails the photo
before any model or cloud request. A valid reply without a location is not a
failure.
These are external network calls independent of optional cloud AI fallback.
The configured provider/model determines where inference data is sent. This is
not a fully offline pipeline by default.

## Durable storage

| Storage | Contents and lifetime |
|---|---|
| Lightroom Documents/LR Stock Metadata Jobs by default | Local manifest, previews, active pointer, downloaded completed result, and applied marker. Kept until deleted on request or by a separate cleanup |
| Server `_jobs/` by default | Manifest, upload hashes, JPEGs, status, photo checkpoints, landmark lists, agency-review state, model-failure diagnostics, final result. Kept until deleted on request or by a separate cleanup |
| Resized inference artifacts | The adapter can create `_resized_for_ai/` intermediates alongside processing data |

Server relative paths resolve from the process working directory; launch from
the repository root to get the documented default locations. Manifests can
include catalog paths, filenames, and IDs. There is no application-level
encryption.

Neither the server nor the plug-in deletes jobs by itself, so finished jobs
accumulate on disk unless they are deleted on request or by a separate cleanup
you set up. Deletion is **permanent**: results removed before they are applied
are lost. The server doesn't know whether a job was applied. See
[server rules](../server/README.md#removal-of-old-jobs) and
[recovery](../README.md#old-job-removal).

Individual server file writes use temporary files and atomic replacement.
This does not turn a collection of files or catalog batches into a single
transaction. Active worker bookkeeping is process-local; use one Uvicorn
process with the filesystem store, not multiple independent server processes
sharing job ownership.

### Duplicate safeguards and limits

- Client IDs plus input fingerprints reuse an identical manifest and reject
  reuse with different input.
- Preview hashes acknowledge identical uploads and reject conflicting bytes.
- Complete upload is required before queueing. The runner avoids duplicate
  active execution within its own process and returns completed state for a
  completed job rather than regenerating it.
- Photo checkpoints skip completed generation on resume. Comparative review
  has its own persisted state so review work can also be recovered.
- Results are cached before catalog writes. Catalog identity and photo/result
  membership are checked. The active job's applied flag prevents normal
  reapplication after that flag is saved.

There is no per-photo applied checkpoint. Writes occur in groups of 25, and the
applied flag is saved only after all groups succeed. If catalog writes partially
succeed, or the process stops before saving that flag, retry can reapply output.
There is no snapshot-based stale-metadata protection against later manual edits.
These mechanisms reduce duplicates; they are not a distributed exactly-once
guarantee.

## Recovery, cancellation, and rollback

| Event | Current behavior |
|---|---|
| Lost upload/queue response | Recover the saved local job identity and query/upload missing previews |
| Server restart during running job | Startup marks it interrupted; the client offers explicit Resume Job |
| One photo times out, stays invalid, fails a location lookup, lacks GPS or is unreadable | Other photos continue; job ends failed and resumable, without agency review |
| Three consecutive model timeouts or lookup failures, in any mix | Job stops and reports the photos not attempted |
| Model server unreachable, HTTP or configuration error | Job stops at once; completed checkpoints are retained |
| Agency-review failure | Job becomes failed; completed batches are retained |
| Running work no longer wanted | No server cancellation API; running jobs cannot be deleted |
| Failed/interrupted job no longer wanted | Client offers confirmed deletion of server job and local previews |
| Catalog application error | Cached result remains for retry; earlier successful writes can remain |
| Unwanted successful metadata | No dedicated rollback command; recover appropriate catalog metadata with Lightroom tools/backups and verify |

Cancelling an export/upload dialog is not equivalent to cancelling a server
job. Deletion removes stored recovery artifacts and does not undo catalog
writes. There is no automatic pre-edit metadata restoration. Keyword addition
and scalar-field replacement have different effects on a retry; review actual
state first.

## Configuration and compatibility

[config.py](../server/config.py) implements nonempty YAML, then supported
environment variables, then defaults. Settings are loaded at import/startup.
The configuration example and plug-in initial URL use different ports; the setup guide
deliberately tells users to set Lightroom to the configured server port.

The documentation review ran 43 unit/mock tests on the existing Windows Python
3.14.4 environment. The stated Python 3.10+ syntax requirement, Lightroom SDK
minimum, and configured model IDs are not a full tested compatibility matrix.
Actual Lightroom UI, GPS export, model accuracy, geocoding, and cloud fallback
need a manual one-photo check in the intended installation.

See [compatibility](../README.md#requirements-and-compatibility),
[update instructions](../README.md#updating-an-installation),
[metadata overwrite semantics](../README.md#metadata-written-and-limitations),
and [security boundaries](../SECURITY.md).
