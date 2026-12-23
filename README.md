# LR Stock Metadata Server

Generate titles, captions, keywords, and agency-routing metadata for photos
in **Adobe Lightroom Classic**, using a local vision model and optional cloud
fallback. This tool edits catalog metadata, not Develop settings, and does not
upload submissions to stock agencies.

The project has two parts: a Lightroom plug-in and a Python FastAPI server.
Submit previews as a background job, then use a second Lightroom command to
download and apply the finished metadata.

## Contents

- [Requirements and compatibility](#requirements-and-compatibility)
- [Setup](#setup)
- [First job: one-photo walkthrough](#first-job-one-photo-walkthrough)
- [Metadata written and limitations](#metadata-written-and-limitations)
- [Architecture and data flow](#architecture-and-data-flow)
- [Agency routing](#agency-routing)
- [Recovery and rollback](#recovery-and-rollback)
- [Updating an installation](#updating-an-installation)
- [Troubleshooting](#troubleshooting)
- [Privacy, development, and license](#privacy-development-and-license)

## Requirements and compatibility

| Component | Requirement and evidence |
|---|---|
| Lightroom | Lightroom Classic, separately installed and licensed. The plug-in declares SDK/minimum 6.0 and version 1.5.0. No tested Lightroom release matrix is established. |
| Python | Source uses Python 3.10+ syntax. The existing Windows Python 3.14.4 environment passed 43 mocked/unit tests during this documentation review; other versions were not tested in this review. |
| Model server | LM Studio or a compatible OpenAI-style endpoint with an image-capable model loaded. Model IDs are configurable, not a tested compatibility list. |
| Photos | Every submitted photo needs GPS in the catalog, and Lightroom must export JPEG previews with readable GPS EXIF. The server rejects previews without GPS. |
| Network | Model server access plus configured location lookups. Disabling cloud AI fallback does not make the pipeline offline. |

Model weights and inference runtimes are not bundled. Hardware requirements
depend on the model. Automated tests do not establish metadata accuracy, actual
Lightroom application behavior, or a real model/version compatibility matrix.

## Setup

### 1. Install the server

In PowerShell:

```powershell
git clone https://github.com/emadaljumah-camel/lr-stock-metadata-server.git
cd lr-stock-metadata-server
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r server\requirements.txt
```

Use a Python interpreter meeting the requirements above. Run subsequent server
commands from the repository root. For an existing installation, preserve its
environment and follow [Updating an installation](#updating-an-installation).

### 2. Configure the model and server

The tracked [server/config.example.yaml](server/config.example.yaml) is a
configuration template with blank cloud credentials. For machine-specific
settings, copy it **outside the repository** and select that copy with
`LR_METADATA_CONFIG`. For example, on first setup:

```powershell
$settingsFolder = Join-Path $env:LOCALAPPDATA "LRStockMetadata"
New-Item -ItemType Directory -Force -Path $settingsFolder | Out-Null
Copy-Item server\config.example.yaml (Join-Path $settingsFolder "config.yaml")
$env:LR_METADATA_CONFIG = Join-Path $settingsFolder "config.yaml"
```

Do not recopy over an existing private configuration. This environment variable
applies to the current shell and processes started from it; set it again or
persist it deliberately for later launches.

Alternatively, on first setup copy `server/config.example.yaml` to
`server/config.yaml`, which is ignored and remains the default local path.
Existing installations keep that file and its settings unchanged. Do not
overwrite an existing local configuration. The example is not loaded directly.

Edit these entries in that configuration, keeping the other sections:

```yaml
server:
  host: "localhost"
  port: 8003

models:
  lm_studio_base_url: "http://localhost:1234/v1"
  hybrid_local_model: "YOUR-EXACT-LOADED-VISION-MODEL-ID"
  allow_cloud_fallback: false
```

Load an image-capable model in LM Studio and start its API server. Replace the
placeholder with the exact ID exposed by that server:

```powershell
Invoke-RestMethod http://localhost:1234/v1/models
```

**Nonempty YAML values take precedence over environment variables**, then
built-in defaults apply. This differs from many applications. An environment
variable will not override an already populated YAML setting. The selected
configuration is read at import/startup; restart after changes.

Set temperature and output limits in LM Studio; the server sends neither.
`models.request_timeout_seconds` (180) and
`metadata.agency_review.request_timeout_seconds` (900) limit how long it waits
for a reply. See [server configuration](server/README.md#configuration).

The configuration example uses port **8003**, but the plug-in's initial URL
uses **8008**. Set the plug-in URL explicitly in step 4. If no configuration is
available, the backend's built-in port fallback is also 8008.

### 3. Start the server

From the repository root, in the shell containing your configuration selection:

```powershell
.\run_server.bat
```

The launcher reads host/port from the selected server configuration and uses
the repository's virtual environment. Leave the server and model runtime
running. Check availability in another shell:

```powershell
Invoke-RestMethod http://localhost:8003/health
```

Expect `status: ok`. Health does not verify image inference, GPS, geocoding,
or agency-review completion.

### 4. Install and configure the Lightroom plug-in

1. In Lightroom Classic, open **File > Plug-in Manager > Add**.
2. Select the complete
   [LRStockMetadata.lrplugin](lightroom-plugin/LRStockMetadata.lrplugin/) folder.
3. Select **05 LR Stock Metadata**.
4. Under **LR Stock Metadata Server**, set **Server URL** to
   `http://localhost:8003`. Do not add `/health` or `/jobs`.
5. Check **Local job storage**. Its default is **LR Stock Metadata Jobs**
   under your Documents folder.

Saved Lightroom preferences override `PluginConfig.lua`. Editing that source
file does not replace a previously saved URL.

For two computers, bind the server to a reachable private interface, restrict
firewall access to the Lightroom computer, and use its private server address
instead of localhost. Keep LM Studio private. The API has no authentication or
built-in TLS; do not expose it to the public internet. See [SECURITY.md](SECURITY.md).

### Optional cloud fallback

Keep `allow_cloud_fallback: false` if you do not want cloud AI fallback.
To enable it, select `gemini` or `openai` as `fallback_provider` and configure
its model. Leave YAML API-key entries blank and supply credentials through
`GEMINI_API_KEY` or `OPENAI_API_KEY`. A populated YAML key takes precedence.

Fallback can transmit previews and processing context to a cloud provider and
incur charges. Independently, GPS-based lookups can contact Nominatim and
Wikipedia even with fallback disabled. See [data handling](SECURITY.md#data-handling).

## First job: one-photo walkthrough

Use a backed-up test photo with readable GPS and a correct capture date.

1. Select the photo in Lightroom's Library module.
2. Run **Library > Plug-in Extras > Generate Stock Metadata**.
3. Choose **Overwrite** or **Skip Existing** in the metadata prompt.
   If any photo to be submitted has no readable GPS, the plug-in lists up to
   20 filenames and stops; nothing is exported or submitted.
4. Wait for the job-queued acknowledgment. No catalog metadata is changed by
   submission.
5. Keep the server and model running. After acknowledged submission, Lightroom
   can be closed or disconnected while the server processes.
6. Reconnect and run **Check Job Status / Apply Results**.
7. If still running, check again later. For a completed job, this command
   validates and applies the downloaded results; there is no separate
   per-photo recommendation approval screen.
8. Inspect title, caption, keywords, and Instructions in Lightroom.

The example does not promise particular wording or agency acceptance. Review
names, dates, locations, trademark/release implications, and keyword accuracy.
The current overwrite choice is made during submission; check-results is an
application command, not a read-only preview.

## Metadata written and limitations

| Field | Application behavior |
|---|---|
| Title | Replaced by generated title |
| Caption | Replaced by generated description |
| Keywords | Generated keywords are added; existing keywords are not cleared |
| Instructions | Replaced by the generated agency-routing tag |
| Editorial/commercial | Returned classification; do not infer a dedicated Lightroom release field was updated |

**Skip Existing** excludes a photo only when, at submission time, it has all of
these: a title, a caption, at least one keyword, and one of the four
[agency routing tags](#agency-routing) in Instructions. Other Instructions text
does not count as routing. A photo missing any of the four is submitted, and its
title, caption, and Instructions are replaced, including any you wrote by hand.
**Overwrite** submits every selected photo. In both cases keywords are added
rather than replaced.
If Lightroom returns an error while reading these fields, **Skip Existing**
stops with "Could not read existing metadata." and submits nothing.

The plug-in does not write GPS, capture date, city, country, releases, or Develop
adjustments back to Lightroom. The location looked up from preview GPS and the
preview's capture date contribute to generated text. It does not submit files to
Getty, Adobe Stock, or Shutterstock.

The plug-in sends only a photo ID, filename, and preview for each photo, not
camera or catalog location fields. The server reads GPS and date from the
preview itself.
Previews are JPEG, exported into a 1200-by-1200 bounding box with metadata
preservation requested. Original-format eligibility depends on Lightroom
export; there is no documented complete source-format matrix or dedicated
video workflow.

## Architecture and data flow

```mermaid
flowchart LR
    L[Lightroom plug-in] -->|Manifest and JPEG previews| A[FastAPI server]
    A --> M[Local vision model]
    A --> F[Optional cloud fallback]
    A --> G[Nominatim and Wikipedia]
    A <--> J[Filesystem jobs and checkpoints]
    A -->|Completed metadata| L
    L <--> S[Local recovery state]
    L --> C[Lightroom catalog]
```

AI proposes metadata; server contracts and routing policies constrain it;
Lightroom validates downloaded result membership/types and performs catalog
writes. Unlike AutoDevelop-AI, this application has **no learning database**.

Durable IDs, upload hashes, photo checkpoints, cached results, and a local
applied-job flag reduce repeated work. They do not make server files and catalog
writes a single transaction. See [architecture, design, and workflow](docs/ARCHITECTURE.md).

## Agency routing

The Instructions field contains one of:

- `agency:getty_editorial`
- `agency:getty_commercial`
- `agency:adobe_shutterstock`
- `agency:shutterstock_editorial`

The initial metadata pass establishes editorial/commercial classification.
Optional comparative review can change destination while preserving that
classification. Sequence review uses merit, technical thresholds, and diversity.

The review also keeps Getty varied, in this order: group review, a second look at
commercial near misses, a pick of views that show the place for each shoot of 8
or more, the duplicate check, at most 3 Getty photos within 300 m, and at most
30% of each shoot of 8 or more. The duplicate check and the 3-photo limit work
within 10-minute periods, so a long stay with changing light can send more
photos from one place. The pick aims for at least 10%, but the later steps only
remove photos, so **Getty can end under that minimum**. None of this is a quota
or acceptance guarantee. See
[variety and balance](server/README.md#variety-and-balance) for the rules and
settings.

## Recovery and rollback

Only one active client job is tracked at a time. Use
**Check Job Status / Apply Results** before creating a replacement.

| Situation | Behavior |
|---|---|
| Upload response lost | Recover the saved job; acknowledged previews need not be uploaded again |
| Server running | Check later; there is no running-job cancel endpoint |
| Some photos failed | The others are saved; the dialog lists up to 20 `filename: reason` lines. Resume Job retries only the unfinished photos |
| Location lookup failed | The photo is listed as failed and gets no metadata; Resume Job looks it up again |
| Model stalled or lookup service down | The job stops after 3 consecutive photos fail by model timeout or location lookup, and says how many photos were not attempted |
| Failed/interrupted server job | Choose Resume Job; completed photo/review checkpoints can be reused |
| Failed/interrupted job no longer wanted | More Options offers confirmed deletion of server artifacts and local previews |
| Result downloaded but application failed | Cached results remain for retry; inspect possibly changed photos first |
| Job marked applied | Ordinary rechecking does not apply it again |
| Completed job removed by a cleanup, results never downloaded | The results are lost; choose **Clear Job** and submit again. See [old job removal](#old-job-removal) |

Application uses **batches of 25 photos**, not a single all-or-nothing batch.
Earlier writes can remain if a later batch fails. A local applied flag is saved
after the entire operation, so interruption can leave partial catalog changes
without that flag. There is no saved per-photo pre-edit snapshot or automatic
metadata rollback. Retrying can overwrite newer title/caption/Instructions.

Cancelling an export/upload dialog stops that client activity; it does not
cancel server work already queued. Deleting a job does not undo catalog changes.
Use Lightroom's available Undo/History or catalog backup as appropriate, and
verify restoration. Photo-edit History alone should not be assumed to recover
all catalog metadata.

## Old job removal

The server and plug-in don't delete jobs by themselves. A finished job stays,
with its previews and results, until it is deleted on request or by a separate
cleanup that you set up. **Without such a cleanup, jobs use more and more disk
space**, both in the server's job folder and in the plug-in's local job storage
on each Lightroom computer.

Deletion on request means **Delete Job** for a failed or interrupted job in
**Check Job Status**, or `DELETE /jobs/{job_id}` for any job that isn't
running, which removes only the server's copy. **Deletion is permanent.** Photos
and metadata already applied in the Lightroom catalog aren't affected.

**If a cleanup removes a job before its results are applied, they are lost.**
When the server no longer has the job, **Check Job Status** says it wasn't found
and offers **Clear Job**. Until cleared, the job stays active and blocks new
submissions. Choose **Clear Job**, then submit those photos again.

A cleanup of your own should leave the active job's local folder, the one named
in `active_job.json`. Without that folder, **Check Job Status** stops with an
error and can't offer **Clear Job**.

## Updating an installation

Server version 1.7.0 gives the model better [landmark names](server/README.md#landmark-names):
besides the nearest places, the best-known visible ones. Wikipedia now receives
the position rounded to about 100 m, and each job also stores the lists sent.
No configuration change is needed; `geocoding.wikipedia_known_limit: 0` sends
the nearest places only. The plug-in is unchanged.

Server version 1.6.0 and plug-in version 1.5.0 no longer delete jobs by
themselves. `server.job_retention_days` no longer does anything and can be
removed from your configuration. See [old job removal](#old-job-removal).
Update both: a 1.5.0 server still deletes old completed jobs, and a 1.4.0
plug-in still deletes old local job folders.

Version 1.4.0 introduced that automatic removal. Updating from an earlier
version straight to the versions above doesn't start it.

Server version 1.5.0 added [variety and balance](server/README.md#variety-and-balance)
limits to the agency review, so fewer photos can go to Getty. An agency review
interrupted before that update starts again; finished titles and descriptions
are kept. `target_getty_ratio` is now ignored.

1. Finish the active job or delete it before updating. Stop the server and
   close/reload Lightroom as appropriate. Update the server and plug-in
   together: version 1.2.0 removed the photo `context` field, so unfinished jobs
   created by 1.1.0 cannot be resumed. From 1.3.0, set temperature in LM Studio
   before restarting; old temperature and token settings are ignored.
2. Back up the catalog, private YAML, configured job directories, and local
   plug-in state.
3. Check `git status --short` and preserve local edits. For a clean checkout,
   use `git pull --ff-only`; do not discard changes to force an update.
4. Keep the existing virtual environment and run
   `.\.venv\Scripts\python.exe -m pip check`. Review requirement changes
   separately; these update instructions do not upgrade dependencies.
5. If the plug-in loads from this checkout, reload it in Plug-in Manager or
   restart Lightroom. If installed as a separate copy, update the complete
   plug-in folder with Lightroom closed, preserving configured job storage.
6. Preserve private configuration and reselect `LR_METADATA_CONFIG` before
   restarting. Do not overwrite it with the configuration example.
7. Check health and run one complete GPS-enabled test job before a large batch.

There is no promised migration compatibility for every historical job snapshot.
Keep backups and avoid mixing server/plug-in versions during an active job.

## Troubleshooting

| Problem | Check |
|---|---|
| Cannot connect | Match plug-in URL to server port 8003, not the initial 8008 default |
| Environment setting ignored | Nonempty YAML takes precedence; check selected config and restart |
| Photos without GPS warning | Run Fill Missing Location Metadata or remove the listed photos, then submit again |
| Server reports missing GPS | Verify the exported preview contains GPS EXIF |
| Could not read existing metadata | Lightroom returned a read error; nothing was submitted |
| Health works but generation fails | Check model ID, image support, GPS, location lookups, and server errors |
| `Location lookup failed` | Check the server computer's internet connection and the service named, then choose Resume Job. Agency review runs only once every photo has succeeded |
| Existing photos skipped | Skip Existing skips only photos with title, caption, keywords and agency routing; choose Overwrite to include them |
| Metadata unchanged after submission | Run Check Job Status / Apply Results |
| Stuck active job | Recover/check it; failed/interrupted jobs offer resume or confirmed deletion |
| Apply error | Inspect partial writes; cached results can be retried without regeneration |
| Check Job Status says the job wasn't found | The server no longer has the job; choose **Clear Job** and see [old job removal](#old-job-removal) |
| Cloud fallback fails | Check enabled flag, provider/model, and blank-YAML/environment key handling |

## Privacy, development, and license

Previews can contain GPS and other embedded metadata. Server jobs, raw model
diagnostics, uploaded images, and local recovery artifacts can be retained.
The application doesn't delete them by itself (see
[old job removal](#old-job-removal)), and there is no application-level
encryption.
See [SECURITY.md](SECURITY.md) before sharing data or enabling network access.

Run the automated suites from the repository root:

```powershell
.\.venv\Scripts\python.exe -m unittest server.test_async_jobs server.test_agency_reviewer server.test_photo_metadata_adapter server.test_job_reliability server.test_location_lookup server.test_agency_balance -q
```

These use mocks and synthetic fixtures.
See [CONTRIBUTING.md](CONTRIBUTING.md), [server API documentation](server/README.md),
and [plug-in guide](lightroom-plugin/LRStockMetadata.lrplugin/README.md).

Original project code and documentation use the [MIT license](LICENSE).
External libraries, services, models, Adobe software, and data have separate
terms; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
