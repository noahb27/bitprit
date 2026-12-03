# Railway cloud worker

This is the same paper-only recorder and frozen-model inference worker as the
local CLI. It has no real-order path, paid LLM calls, or automatic training or
promotion. The normal $5 inclusive entry cap remains in force. With a new
database it records data and WAIT / UNTRAINED decisions.

## Deploy

1. Confirm the account has free/trial credits available. Do not upgrade or add
   paid billing for a free test. Trial limits and network eligibility are
   account-specific; free credits do not guarantee a full month of uptime.
2. Create one private Railway project and one empty worker service. No public
   domain or port is required.
3. Attach a persistent volume at `/data` **before** connecting the source. Start
   with 500 MB. Configure exactly one replica and at most 0.5 GB memory and
   1 vCPU. Disable PR environments to avoid duplicate recording and costs.
4. Connect this branch/commit from `noahb27/bitprit`. Railway uses the included
   Dockerfile and `railway.json`. The entry point refuses to run if `/data` is
   not a mount point; the SQLite database is `/data/quarter-hour.sqlite3`.
5. Wait for deployment SUCCESS, then inspect runtime logs and source status.
   Cloud logs include a compact health summary on startup and every 12 samples
   (about one minute), including source readiness, record counts and quality.
   The compatibility candidate shows `failures` for feed failures and
   `paper_policy_failures` for additional simulated execution restrictions.
   Review [contract compatibility and the read-only acceptance check](KALSHI_COMPATIBILITY.md).
   HTTP 403, network restrictions, missing orderbooks, or missing targets must
   be reported as unavailable data. A running process alone does not establish
   live-feed readiness. Do not bypass provider restrictions.

Keep this deployment pinned to a reviewed commit while other development
continues. Do not run a second worker against this database. This container
includes only the runtime package, with no local databases, secrets, research
dependencies, or sample performance.

## Operate

Using Railway's service shell, commands run from `/app`:

```sh
python -m quarter_hour --db /data/quarter-hour.sqlite3 --volume-limit-mb 500 storage
python -m quarter_hour --db /data/quarter-hour.sqlite3 --volume-limit-mb 500 status
python -m quarter_hour --db /data/quarter-hour.sqlite3 decisions --limit 5
python -m quarter_hour --db /data/quarter-hour.sqlite3 report
```

Use `storage` first when space is low. This command measures the filesystem
without opening SQLite. The cloud worker uses the smaller of filesystem free
space and the remaining 500 MB budget for files on `/data`, including its WAL
and any old backups. Periodic health logs include both measures. The worker
logs `storage_warning` at 100 MB of headroom and `storage_stop` at 50 MB or
below, using decimal MB. It checks before opening a database for a run and
before each recording cycle. If the disk fills unexpectedly, the stop report
says whether SQLite could save the shutdown event. Storage stops exit
successfully with the existing Railway `ON_FAILURE` restart policy.

Read the [incident recovery and backup runbook](RECOVERY.md) to preserve
recordings off-volume. The raw database and WAL contain the evidence needed
for reproducible training and evaluation.

## Automatic raw-response archives

Archiving is opt-in. When headroom reaches the existing 100 MB warning, a
single recorder pauses collection and archives a complete SQLite snapshot as
gzip. It reads the stored gzip back, checks both SHA-256 digests, restores the
database, and checks SQLite integrity, foreign keys, counts and recording ranges.
The manifest is published and read back before SQLite removes any archived rows.
An archive failure stops the worker and preserves the raw rows. At 50 MB of
headroom or below the existing storage guard stops the worker before rotation.

Rotation only removes raw API responses older than six hours, keeping responses
from at least one full market window before the earliest unresolved market or
active paper position or intent. Observations, market results, decisions, fills,
model artifacts, and paper state stay in the live database. SQLite checkpoints
and incremental vacuum return space to the filesystem. If headroom after
compaction is still at or below 100 MB, recording stops. Research tables will
eventually fill the volume on their own, so this first rotation policy is not
an indefinite retention plan. Full snapshots overlap and can consume bucket
storage over time. Monitor snapshot size, runtime and bucket usage, and keep a
separate verified recovery copy.

Use a fresh SQLite database on a volume with sufficient space. Enabled runs
initialize new files with incremental vacuum. A legacy database that uses a
different vacuum mode is refused. Preserve it and verify an independent backup
before planning a fresh database or an offline conversion on a copy. A full
volume cannot be brought back into service simply by deploying this release.

Configure one off-volume destination:

| Setting | Value |
| --- | --- |
| `QUARTER_HOUR_ARCHIVE_DIR` | Existing directory on a separate, durable filesystem with hard-link support |
| `QUARTER_HOUR_ARCHIVE_BUCKET` | Private S3-compatible bucket with read and conditional create permissions |
| `QUARTER_HOUR_ARCHIVE_ENDPOINT` | HTTPS S3-compatible endpoint when using a custom provider |
| `QUARTER_HOUR_ARCHIVE_ADDRESSING_STYLE` | `virtual` for Railway Buckets, defaults to `path` for other providers |
| `QUARTER_HOUR_ARCHIVE_PREFIX` | Optional bucket path, defaults to `quarter-hour` |
| `QUARTER_HOUR_ARCHIVE_STAGING` | Existing scratch directory on a different filesystem from the database, typically `/tmp` in the container |

For the bucket option, install `requirements-archive.txt` or set the Docker
build variable `QUARTER_HOUR_INSTALL_ARCHIVE=1`. Configure the S3 region and
credentials using the SDK's normal credential chain, including
`AWS_DEFAULT_REGION`, `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` when needed.
Use private service variables for credentials. The bucket must support
`PutObject` with `If-None-Match: *` and `GetObject`. Before enabling rotation,
confirm the provider's quota and costs, and verify that a synthetic snapshot
can be uploaded and restored using the same credentials. Budget staging for
the uncompressed snapshot plus the compressed file, and provision enough
ephemeral space independently of the volume.

Check logs for `storage_archive`, including its manifest name and remaining
headroom. To restore, fetch the manifest and its named gzip object, verify the
compressed SHA-256, and decompress to a new local file. Compare the manifest's
`sqlite.sha256` and counts to the output of the existing standalone verifier:

```sh
python -m quarter_hour verify-backup /path/to/restored.sqlite3
```

Treat the manifest as the archive record. An interrupted upload can leave a
gzip object without a manifest. Repeating the exact snapshot reuses existing
matching objects, while a changed database produces a new snapshot. A restart
after SQLite commits cleanup can finish returning already free pages to the
filesystem.

SIGTERM is translated to the worker's existing interrupt handler so shutdown
records a stop; a forced kill still leaves an explicit unclean-restart/gap
record next time. SQLite transactions and the volume preserve committed data
across ordinary restarts and redeployments. Removing the volume destroys it.

Monitor credit balance, runtime memory/CPU, errors, source timestamps, and disk
usage in Railway. Free testing must stop when its credit allowance ends rather
than automatically upgrading. PR #2 records live feed and persistence checks
on its pinned commit. Model accuracy and paper results still depend on eligible
recordings and the separate [evaluation protocol](EVALUATION.md).
