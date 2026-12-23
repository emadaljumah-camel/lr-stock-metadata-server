# Security and privacy

## Deployment boundary

The FastAPI service has no client authentication, per-user authorization, or
built-in TLS. Anyone able to reach it can invoke generation and job operations,
including deletion of eligible non-running jobs. Job IDs are not credentials.
Provider API keys authenticate outbound model calls, not incoming clients.

Keep localhost bindings for single-computer use. On a trusted private network,
limit firewall access to the Lightroom computer. A private LAN is not itself
authentication or encryption. Do not expose FastAPI or LM Studio directly to
the public internet. Broader deployments require separately configured access
control, authentication, and encrypted transport.

## Data handling

- Previews preserve embedded metadata by design, including GPS required by the
  current generation path. They can also include capture dates and other EXIF.
- Original filenames and file paths, catalog paths, photo identifiers, generated
  metadata, and model diagnostics can be persisted in jobs or local recovery
  files. Jobs created before version 1.2.0 can also hold camera/location fields.
  Review them before sharing.
- Local inference is local only when the configured endpoint is local. Remote
  endpoints receive image/context input. Enabled cloud fallback can send
  previews and associated processing context to Gemini or OpenAI and incur
  charges; provider policies apply.
- Nominatim reverse lookup and Wikipedia geosearch can receive GPS coordinates
  even when cloud AI fallback is disabled. Nominatim receives the position to 6
  decimals; Wikipedia receives it rounded to 3 decimals (about 100 m), with the
  search radius. That flag is not an offline-mode switch. Empty configuration
  values can fall through to built-in service URLs; do not assume blanking a URL
  disables network access.
- Each job keeps `landmarks.json`: the names, distances and descriptions of the
  places near each photo. It can show where a photo was taken.
- Durable previews, results, review checkpoints, raw model-failure diagnostics,
  and resized inference images can remain on disk. The server and plug-in don't
  delete jobs by themselves: finished jobs stay, with previews and results,
  until they are deleted on request or by a separate cleanup you set up, and
  without one they use more and more disk space. Deletion is permanent but is
  not secure erasure, and results removed before they are applied are lost.
  Cancelling client progress does not erase anything or stop an already-queued
  server job.
- There is no application-level storage encryption. Protect catalogs, job data,
  private configuration, and backups using OS permissions and encryption.

The server defaults to `_jobs/` under the working directory. Earlier versions
may have left files in `_uploads/`; nothing removes them automatically.
The plug-in defaults to Documents/LR Stock Metadata Jobs. Configured locations
can differ. Retain recovery files until work is resolved; deletion is not a
catalog rollback. Stop the server before manual maintenance or backups of job
folders to avoid copying inconsistent in-progress state.

## Credentials and repository hygiene

Keep cloud API-key fields blank in the tracked configuration example. Use
environment variables, or a private YAML file outside the checkout selected
with `LR_METADATA_CONFIG`.
There is no automatic `.env` loader in this project. Nonempty YAML takes
precedence over supported environment variables, including keys.

The tracked example contains an `lm-studio` local-server key placeholder; it is
not protection for this API. Never replace it with a real secret in committed
configuration. Ignore rules cover common runtime folders, but do not erase old
commits or protect arbitrary private files placed elsewhere in the repository.
The default `server/config.yaml` is intentionally untracked and ignored. Keep
production secrets there or in an external configuration, never in the example.
Before publication, scan reachable history as well as the current snapshot;
ignore rules do not protect tracked files or erase historical content.

Do not attach photos, catalogs, GPS-bearing previews, unredacted errors, or raw
job directories to public issues. Rotate exposed credentials; removing them
only from the current file does not remove Git history.

## Known verification limits

Passing tests and a secret scan do not establish security clearance. Dependency
requirements were intentionally left unchanged during documentation preparation.
No comprehensive vulnerability assessment or dependency upgrade was performed
for this repository as part of that work. Inspect the installed dependency set
before processing untrusted images or deploying more broadly.

## Reporting a vulnerability

Use GitHub's private **Report a vulnerability** option if enabled. If it is not
available, open an issue requesting a private contact channel without exploit
details, credentials, GPS, or personal data. Share a sanitized reproduction,
affected commit/version, and impact over the agreed private channel.

There is no guaranteed response time. Fixes target the current main branch;
older snapshots do not have a separate maintenance commitment.
