# Watch folders

A Python tool that watches a folder inside a GitHub repo — by default `users/` —
for **new subfolders**. Each new folder is a task: it contains screenshots and an
optional `prompt.txt`. The watcher runs the pinned standalone OpenCode CLI over
those images and writes the model's answer to `response.json` in the same folder
(committed back to the repo).

It is built to run for a bounded stretch (default: **4 hours**) inside a GitHub
Actions job, but it runs anywhere Python does.

## How it works

1. On the first poll it records the folders already present as a **baseline**
   (so existing folders are not treated as new).
2. On every later poll it compares the current folders against what it has seen.
   Each **new** folder is processed:

   ```
   2026-12-01T17:20:03 INFO    NEW FOLDER: users/alice
   2026-12-01T17:20:04 INFO    running opencode for users/alice (3 image(s))
   2026-12-01T17:20:12 INFO    saved users/alice/response.json
   ```

3. A folder is only solved once it is **complete**: `n.txt` (a single number, the
   expected screenshot count) must be present and the number of images must match
   it. Until then the folder is left pending and re-checked on every poll:

   ```
   ... INFO    PENDING users/alice: waiting for screenshots 2/3
   ```

4. When complete it attaches every screenshot, runs
   `opencode run "<default prompt>" --file …`, and writes the answer to
   `response.json` (committed back in API mode). The default prompt asks for only
   the final optimized C++17 solution, and the output is cleaned to bare code —
   **no indentation, no comments, no explanation**.
5. When the configured duration ends, or it receives `SIGTERM`/`SIGINT`, it saves
   state and exits cleanly.

State lives in `state.json` (which folders have been seen so far).

## Task folder format

```
users/<task>/
  n.txt               # required: total number of screenshots that will arrive
  1.png 2.jpg ...     # that many screenshots (any names/order; order inferred)
  response.json       # solution code only (flush-left, no comments)
```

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
| `--opencode-bin` | `OPENCODE_BIN` | `tools/opencode/opencode` | OpenCode launcher/binary |
| `--model` | `OPENCODE_MODEL` | `tokenharbor/deepseek-v4.1-flash:free` | provider/model to use |
| `--opencode-base-url` | `OPENCODE_BASE_URL` | `https://tokenharbor.ai/v1` | provider API base URL |
| `--opencode-timeout` | `OPENCODE_TIMEOUT` | `600` | per-folder solve timeout (seconds) |
| `--solve` / `--no-solve` | — | auto | force enable/disable running OpenCode |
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
- `GITHUB_REPOSITORY` is provided automatically.
- Solving needs the **`TOKENHARBOR_API_KEY`** repository secret (the API key for
  the pinned OpenCode provider); it is injected at runtime and never committed.
- Committing `response.json` back to the repo needs `contents: write` (already
  set in the workflow).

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
