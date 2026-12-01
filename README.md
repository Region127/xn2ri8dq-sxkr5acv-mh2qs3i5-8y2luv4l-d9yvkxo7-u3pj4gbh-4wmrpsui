# Watch folders

A small Python tool that watches a folder inside a GitHub repo — by default
`users/` — and prints any **new subfolder** that appears while it runs.

It is built to run for a bounded stretch (default: **4 hours**) inside a GitHub
Actions job, but it runs anywhere Python does. State stays local; nothing is
written back to a repo unless you choose to commit it later.

## How it works

1. On the first poll it records the folders already present as a **baseline**
   (so it does not report existing folders as new).
2. On every later poll it compares the current folders against what it has seen
   and prints anything new:

   ```
   2026-12-01T17:20:03 INFO    NEW FOLDER: users/alice
   ```

3. New folders are also surfaced as an Actions notice and in the job summary.
4. When the configured duration ends, or it receives `SIGTERM`/`SIGINT`, it saves
   state and exits cleanly.

State lives in `state.json` (which folders have been seen so far).

## Run it locally

```bash
pip install -r requirements.txt
```

**Without a token, against a local folder** (easiest way to test the logic):

```bash
mkdir -p /tmp/users/alice
python .github/workflows/watch_folders.py --local-path /tmp/users --interval 5 --duration 20s
```

Add a folder in another terminal while it runs and watch it get reported.

**Against the real repo** (needs a token for a reasonable rate limit):

```bash
export GITHUB_TOKEN=ghp_xxx        # read access to the repo is enough
export GITHUB_REPOSITORY=owner/repo
python .github/workflows/watch_folders.py --path users --interval 30 --duration 4h
```

A quick one-shot check:

```bash
python .github/workflows/watch_folders.py --repo owner/repo --path users --once
```

## Configuration

Everything can be set with a CLI flag or an environment variable.

| Flag | Env var | Default | Meaning |
| --- | --- | --- | --- |
| `--repo` | `GITHUB_REPOSITORY` | — | `owner/repo` to watch |
| `--token` | `GITHUB_TOKEN` / `GH_TOKEN` | — | API token |
| `--path` | `WATCH_PATH` | `users` | folder to watch inside the repo |
| `--interval` | `POLL_INTERVAL` | `30` | seconds between checks |
| `--duration` | `RUN_DURATION` | `4h` | how long to run (`0` = until stopped) |
| `--state-file` | `STATE_FILE` | `state.json` | where state is kept |
| `--local-path` | `LOCAL_PATH` | — | watch a local dir instead of the API |
| `--api-url` | `GITHUB_API_URL` | `https://api.github.com` | API base (GitHub Enterprise) |
| `--heartbeat-every` | `HEARTBEAT_EVERY` | `10` | log a heartbeat every N polls |
| `--once` | — | off | single check then exit |
| `--log-level` | `LOG_LEVEL` | `INFO` | log verbosity |

Durations accept `30`, `90s`, `15m`, `4h`, `1d`.

## GitHub Actions

The workflow lives at `.github/workflows/watch.yml`. It is a normal file in the
working tree — it only becomes a real workflow once committed, which is
currently disabled.

Notes:
- Actions jobs are killed at **6 hours**; `timeout-minutes: 250` leaves headroom
  for the 4-hour watch plus setup.
- `GITHUB_REPOSITORY` and `secrets.GITHUB_TOKEN` are provided automatically, so
  no extra secrets are needed for the same-repo case.

## Running continuously (chained runs)

When a run finishes its 4 hours, the last step dispatches the workflow again, so
the watch keeps going indefinitely.

How it works:
- The re-trigger uses `gh workflow run` (a `workflow_dispatch`), authorised by
  the built-in `GITHUB_TOKEN` with `actions: write`. GitHub documents that
  `workflow_dispatch` and `repository_dispatch` **always** create runs even when
  triggered by `GITHUB_TOKEN`.
- The next run is queued only if the watch step **succeeded**, so a broken
  config stops the chain instead of looping on failures.
- `concurrency: watch-users` with `cancel-in-progress: false` keeps runs from
  overlapping.
- State is carried between runs with `actions/cache` (key `watch-state-*`), so
  **no commits and no artifacts** are needed. Without it, folders created in the
  gap between two runs would be absorbed into the new baseline and missed.

To start it: trigger the workflow once (`gh workflow run watch.yml`, or the
**Run workflow** button). Each run then queues the next. To stop it, cancel the
running job and any queued one; the queue will drain.

> [!IMPORTANT]
> This is effectively a 24/7 daemon and burns roughly 720 runner-minutes per
> day. It is free on public repositories, but on a private repo it will consume
> your included Actions minutes quickly and then bill you. If you only need
> periodic checks, prefer a `schedule:` cron with short runs instead — do not
> enable both at once.

Bootstrap note: `workflow_dispatch` only works once the workflow file exists on
the repository's **default branch**.

## Rate limits

With a token you get 5,000 requests/hour; at a 30s interval this tool uses about
120/hour, so there is plenty of headroom. Unauthenticated requests are capped at
60/hour, which is why a token is strongly recommended even for public repos.

## Scope notes

- Recreated folders: a folder that was seen, deleted, and re-created is **not**
  reported again (state keeps the union of everything seen). Say the word if you
  would rather re-report reappearances.
- Only immediate subfolders of `--path` are watched, not deeper descendants.
