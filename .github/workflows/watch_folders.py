#!/usr/bin/env python3
"""Watch a folder in a GitHub repo for newly created subfolders.

Polls the GitHub API for ``WATCH_PATH`` (default: ``users``) and prints any
subfolder that appears while the tool is running. Built to run for a bounded
duration (default: 4 hours) inside a GitHub Actions job, but it works locally
too and can even read a local directory instead of the API for testing.

Nothing is written back to the repo unless ``STATE_FILE`` lives inside it and
you choose to commit it yourself. By default state stays local.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import requests

log = logging.getLogger("watch_folders")

API_VERSION = "2022-11-28"
DEFAULT_API_URL = "https://api.github.com"
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


# --------------------------------------------------------------------------- #
# Config & helpers
# --------------------------------------------------------------------------- #
def parse_duration(text: str | float | int) -> float:
    """Parse ``30``, ``90s``, ``15m``, ``4h`` or ``1d`` into seconds."""
    text = str(text).strip().lower()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text)
    if not match:
        raise ValueError(f"cannot parse duration: {text!r}")
    value = float(match.group(1))
    unit = match.group(2) or "s"
    return value * UNITS[unit]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Config:
    repo: str | None
    token: str | None
    watch_path: str
    poll_interval: float
    run_duration: float
    state_file: Path
    api_url: str
    local_path: Path | None = None
    heartbeat_every: int = 10

    @property
    def source(self) -> str:
        return f"local dir {self.local_path}" if self.local_path else f"{self.repo}/{self.watch_path}"


@dataclass
class State:
    """Which folders we have already seen in ``watch_path``."""

    initialized: bool = False
    seen: set[str] = field(default_factory=set)
    updated_at: str | None = None

    @classmethod
    def load(cls, path: Path) -> "State":
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("could not read state file %s (%s); starting fresh", path, exc)
            return cls()
        return cls(
            initialized=bool(raw.get("initialized", False)),
            seen=set(raw.get("seen") or []),
            updated_at=raw.get("updated_at"),
        )

    def save(self, path: Path) -> None:
        self.updated_at = utcnow()
        payload = {
            "initialized": self.initialized,
            "seen": sorted(self.seen),
            "updated_at": self.updated_at,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)


def announce(title: str, message: str) -> None:
    """Surface something in the Actions UI and step summary, if available."""
    print(f"::notice title={title}::{message}", flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(f"- **{title}**: {message}\n")
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# GitHub access
# --------------------------------------------------------------------------- #
class GitHubClient:
    def __init__(self, repo: str, token: str | None, api_url: str, session: requests.Session):
        self.repo = repo
        self.api_url = api_url.rstrip("/")
        self.session = session
        self._headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "watch-folders",
        }
        if token:
            self._headers["Authorization"] = f"Bearer {token}"
        self._default_branch: str | None = None

    def default_branch(self) -> str:
        if self._default_branch is None:
            resp = self.session.get(
                f"{self.api_url}/repos/{self.repo}", headers=self._headers, timeout=30
            )
            resp.raise_for_status()
            self._default_branch = resp.json()["default_branch"]
        return self._default_branch

    def _tree(self, tree_sha: str) -> dict:
        resp = self.session.get(
            f"{self.api_url}/repos/{self.repo}/git/trees/{tree_sha}",
            headers=self._headers,
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()

    def subfolders(self, path: str) -> set[str] | None:
        """Return the immediate subfolder names of ``path``.

        ``None`` means the folder does not exist (yet). Uses the Git Trees API
        so it is not limited by the Contents API's 1000-entry cap.
        """
        parts = [p for p in path.strip("/").split("/") if p]
        tree = self._tree(self.default_branch())
        if not parts:  # watching the repo root
            return {e["path"] for e in tree.get("tree", []) if e["type"] == "tree"}
        sha: str | None = None
        for index, part in enumerate(parts):
            sha = next(
                (e["sha"] for e in tree.get("tree", []) if e["path"] == part and e["type"] == "tree"),
                None,
            )
            if sha is None:
                return None
            if index < len(parts) - 1:
                tree = self._tree(sha)
        assert sha is not None
        listing = self._tree(sha)
        return {e["path"] for e in listing.get("tree", []) if e["type"] == "tree"}


# --------------------------------------------------------------------------- #
# Local directory access (for testing without a token)
# --------------------------------------------------------------------------- #
class LocalClient:
    def __init__(self, path: Path):
        self.path = path

    def subfolders(self, _path: str) -> set[str] | None:
        if not self.path.is_dir():
            return None
        return {p.name for p in self.path.iterdir() if p.is_dir()}


# --------------------------------------------------------------------------- #
# Core logic
# --------------------------------------------------------------------------- #
def poll_once(client, cfg: Config, state: State) -> list[str] | None:
    """Do a single check. Returns the list of new folders, or None on failure."""
    current = client.subfolders(cfg.watch_path)
    if current is None:
        log.warning("folder %r not found in %s", cfg.watch_path, cfg.source)
        return None

    if not state.initialized:
        state.seen = set(current)
        state.initialized = True
        state.save(cfg.state_file)
        log.info("baseline established: %d folder(s) already in %s", len(state.seen), cfg.source)
        return []

    new = current - state.seen
    if new:
        for name in sorted(new):
            message = f"{cfg.watch_path}/{name}"
            log.info("NEW FOLDER: %s", message)
            announce("New folder", message)
        state.seen |= new
        state.save(cfg.state_file)
    return sorted(new)


def interruptible_sleep(seconds: float, stop_event: threading.Event) -> None:
    end = time.monotonic() + seconds
    while not stop_event.is_set():
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        stop_event.wait(min(0.5, remaining))


def handle_http_error(exc: requests.HTTPError, stop_event: threading.Event) -> None:
    resp = exc.response
    if resp is None:
        log.error("request failed: %s", exc)
        return
    remaining = resp.headers.get("x-ratelimit-remaining")
    if resp.status_code in (403, 429) and remaining in (None, "0"):
        reset = resp.headers.get("x-ratelimit-reset")
        wait = 60.0
        if reset and reset.isdigit():
            wait = max(1.0, float(reset) - time.time()) + 1.0
        log.warning("rate limited; sleeping %.0fs until reset", wait)
        interruptible_sleep(wait, stop_event)
    elif resp.status_code == 404:
        log.error("404 not found — check repo name, path and token permissions")
    else:
        log.error("HTTP %s: %s", resp.status_code, resp.text[:300])


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Watch a GitHub folder for new subfolders.")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"),
                        help="owner/repo (default: $GITHUB_REPOSITORY)")
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
                        help="API token (default: $GITHUB_TOKEN or $GH_TOKEN)")
    parser.add_argument("--path", default=os.environ.get("WATCH_PATH", "users"),
                        help="folder to watch inside the repo (default: users)")
    parser.add_argument("--interval", default=os.environ.get("POLL_INTERVAL", "30"),
                        help="seconds between checks (default: 30)")
    parser.add_argument("--duration", default=os.environ.get("RUN_DURATION", "4h"),
                        help="how long to run, e.g. 4h, 90m, 0 = until stopped (default: 4h)")
    parser.add_argument("--state-file", default=os.environ.get("STATE_FILE", "state.json"),
                        help="where to keep local state (default: state.json)")
    parser.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", DEFAULT_API_URL))
    parser.add_argument("--local-path", default=os.environ.get("LOCAL_PATH"),
                        help="watch a local directory instead of the GitHub API (testing)")
    parser.add_argument("--heartbeat-every", type=int, default=int(os.environ.get("HEARTBEAT_EVERY", "10")),
                        help="log a heartbeat every N polls (default: 10)")
    parser.add_argument("--once", action="store_true", help="run a single check and exit")
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    local_path = Path(args.local_path) if args.local_path else None
    if not local_path and not args.repo:
        log.error("no repo given: pass --repo, set $GITHUB_REPOSITORY, or use --local-path")
        return 2

    cfg = Config(
        repo=args.repo,
        token=args.token,
        watch_path=args.path,
        poll_interval=float(args.interval),
        run_duration=parse_duration(args.duration),
        state_file=Path(args.state_file),
        api_url=args.api_url,
        local_path=local_path,
        heartbeat_every=max(1, args.heartbeat_every),
    )

    stop_event = threading.Event()

    def _handle(signum, _frame):
        log.info("received signal %s; shutting down gracefully", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    session = requests.Session()
    client = LocalClient(cfg.local_path) if cfg.local_path else GitHubClient(
        cfg.repo, cfg.token, cfg.api_url, session
    )
    state = State.load(cfg.state_file)

    if cfg.local_path:
        log.info("watching local dir %s (path arg %r is ignored)", cfg.local_path, cfg.watch_path)
    else:
        log.info("watching %s/%s via %s", cfg.repo, cfg.watch_path, cfg.api_url)
        if not cfg.token:
            log.warning("no token set — unauthenticated requests are limited to 60/hour")
    log.info("interval %.0fs, duration %.0fs (%s), state %s",
             cfg.poll_interval, cfg.run_duration, args.duration, cfg.state_file)
    if not state.initialized:
        log.info("no prior state — this run will establish the baseline")

    deadline = time.monotonic() + cfg.run_duration if cfg.run_duration > 0 else None
    polls = 0
    new_total = 0
    try:
        while not stop_event.is_set():
            polls += 1
            try:
                new = poll_once(client, cfg, state)
                if new:
                    new_total += len(new)
                elif new is not None and polls % cfg.heartbeat_every == 0:
                    log.info("heartbeat: %d folder(s) known, 0 new (poll %d)",
                             len(state.seen), polls)
            except requests.HTTPError as exc:
                handle_http_error(exc, stop_event)
            except requests.RequestException as exc:
                log.warning("network error: %s", exc)

            if args.once:
                break
            if deadline is not None and time.monotonic() >= deadline:
                log.info("run duration reached")
                break
            interruptible_sleep(cfg.poll_interval, stop_event)
    finally:
        state.save(cfg.state_file)

    log.info("stopped after %d poll(s); %d new folder(s) found", polls, new_total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
