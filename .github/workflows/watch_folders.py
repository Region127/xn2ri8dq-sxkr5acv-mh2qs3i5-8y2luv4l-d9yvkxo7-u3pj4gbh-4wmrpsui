#!/usr/bin/env python3
"""Watch a folder in a GitHub repo for new subfolders and solve them.

Polls the GitHub API for ``WATCH_PATH`` (default: ``users``). When a new
subfolder appears it is treated as a task folder containing an ``n.txt`` (a
single number = how many screenshots will be uploaded) plus the screenshots
themselves. The folder is only solved once the number of images matches
``n.txt``; then the pinned OpenCode CLI runs over the images and the answer is
written to ``response.json`` in the same folder (committed back in API mode).

Designed for a bounded run (default 4h) inside a GitHub Actions job, but works
locally too via ``--local-path`` for testing without a token.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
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
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
N_FILE = "n.txt"
DEFAULT_PROMPT = """You are an expert competitive programmer specializing in optimized C++17 solutions.

The provided screenshots contain different parts of the same coding problem, but they may be supplied in arbitrary, non-sequential order. Do not assume the file names or attachment order reflect the real sequence. Reconstruct the correct logical order by reading the content of each screenshot first, then analyze them sequentially as a single continuous problem.

PROBLEM ANALYSIS:
- Carefully read the complete problem statement, constraints, input/output formats, examples, and additional instructions.
- Identify the expected solution structure, function signatures, class definitions, and platform-specific requirements.
- Detect any predefined header, footer, boilerplate, or partially written code.
- Identify exactly which portion of the code the user is expected to write in the editable "Code Here" section.

CODE GENERATION:
- Generate only the code that belongs inside the editable coding area.
- Never repeat predefined header or footer snippets.
- Do not include libraries, namespace declarations, main(), class wrappers, or function signatures if they are already provided outside the editable area.
- If only a function body is required, return only that function body.
- If a complete standalone program is required, return the complete program.
- Preserve all required function names, parameter names, return types, class names, and interfaces.
- Strictly follow the question's specific implementation requirements.

OPTIMIZATION AND CORRECTNESS:
- Use the most efficient practical algorithm permitted by the problem constraints.
- Minimize time and space complexity without sacrificing correctness.
- Handle all valid edge cases, boundary conditions, large inputs, duplicates, and integer overflow wherever applicable.
- Avoid unnecessary operations, memory allocations, and redundant computations.
- Ensure compatibility with C++17.
- Internally verify the solution against all provided examples and relevant edge cases before responding.
- Do not hardcode sample outputs or assume undocumented constraints.
- Ensure the generated code integrates correctly with the provided header and footer.

STRICT OUTPUT FORMAT:
- Return only the final insertable C++ code.
- Do not include Markdown code fences or backticks.
- Do not include explanations, reasoning, headings, or complexity analysis.
- Do not include comments of any kind.
- Do not include unnecessary blank lines.
- Use absolutely no indentation.
- Every line must be completely left-aligned, starting at column one, regardless of nesting level.
- Preserve syntactically necessary whitespace and string literal contents.
- Do not include any text before or after the code.

EXECUTION RESTRICTIONS:
- Do not create, modify, or delete any local files.
- Do not execute shell commands or modify the workspace.
- Perform all analysis internally.
- Return the final code directly in the response"""
FORMAT_INSTRUCTION = (
    "\n\nOutput requirements: return ONLY the final C++17 solution code. "
    "No explanation, no markdown code fences, no comments, and no indentation "
    "(every line must be flush-left with no leading spaces). "
    "Provide the most optimized solution possible."
)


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


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)


def clean_solution(text: str) -> str:
    """Reduce model output to bare code: no fences, comments, indentation or blanks."""
    t = strip_ansi(text).strip()
    # If wrapped in a markdown code fence, keep only the fenced block.
    fence = re.search(r"```[a-zA-Z0-9_+.\-]*\n?(.*?)```", t, re.S)
    if fence:
        t = fence.group(1)
    # Remove block and line comments.
    t = re.sub(r"/\*.*?\*/", "", t, flags=re.S)
    t = re.sub(r"//[^\n]*", "", t)
    # Drop indentation and blank lines.
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    return "\n".join(lines)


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
    solve: bool = False
    opencode_bin: Path = Path("tools/opencode/opencode")
    opencode_model: str = "tokenharbor/deepseek-v4.1-flash:free"
    opencode_base_url: str = "https://tokenharbor.ai/v1"
    opencode_timeout: float = 600.0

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

    def _dir_sha(self, path: str) -> str | None:
        parts = [p for p in path.strip("/").split("/") if p]
        if not parts:
            return None
        tree = self._tree(self.default_branch())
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
        return sha

    def subfolders(self, path: str) -> set[str] | None:
        """Return the immediate subfolder names of ``path`` (None if missing)."""
        parts = [p for p in path.strip("/").split("/") if p]
        tree = self._tree(self.default_branch())
        if not parts:  # watching the repo root
            return {e["path"] for e in tree.get("tree", []) if e["type"] == "tree"}
        sha = self._dir_sha(path)
        if sha is None:
            return None
        listing = self._tree(sha)
        return {e["path"] for e in listing.get("tree", []) if e["type"] == "tree"}

    def list_dir(self, path: str) -> list[dict] | None:
        sha = self._dir_sha(path)
        if sha is None:
            return None
        listing = self._tree(sha)
        return [
            {"name": e["path"], "type": e["type"], "size": e.get("size")}
            for e in listing.get("tree", [])
        ]

    def read_raw(self, path: str) -> bytes:
        headers = dict(self._headers)
        headers["Accept"] = "application/vnd.github.raw"
        resp = self.session.get(
            f"{self.api_url}/repos/{self.repo}/contents/{path}",
            headers=headers,
            params={"ref": self.default_branch()},
            timeout=60,
        )
        resp.raise_for_status()
        return resp.content

    def put_file(self, path: str, data: bytes, message: str) -> dict:
        url = f"{self.api_url}/repos/{self.repo}/contents/{path}"
        sha = None
        existing = self.session.get(
            url, headers=self._headers, params={"ref": self.default_branch()}, timeout=30
        )
        if existing.status_code == 200:
            sha = existing.json().get("sha")
        body = {
            "message": message,
            "content": base64.b64encode(data).decode(),
            "branch": self.default_branch(),
        }
        if sha:
            body["sha"] = sha
        headers = dict(self._headers)
        headers["Content-Type"] = "application/json"
        resp = self.session.put(url, headers=headers, json=body, timeout=60)
        resp.raise_for_status()
        return resp.json()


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
# Folder sources: uniform access to a task folder's files
# --------------------------------------------------------------------------- #
class LocalFolderSource:
    is_local = True

    def __init__(self, base: Path):
        self.base = base

    def list_files(self, folder: str) -> list[str]:
        d = self.base / folder
        if not d.is_dir():
            return []
        return sorted(p.name for p in d.iterdir() if p.is_file())

    def materialize(self, folder: str, name: str) -> Path:
        return self.base / folder / name

    def save(self, folder: str, name: str, data: bytes, _message: str) -> str:
        target = self.base / folder / name
        target.write_bytes(data)
        return str(target)


class GitHubFolderSource:
    is_local = False

    def __init__(self, client: GitHubClient, watch_path: str, download_dir: Path):
        self.client = client
        self.watch = watch_path.strip("/")
        self.download_dir = download_dir

    def _rel(self, folder: str, name: str) -> str:
        return f"{self.watch}/{folder}/{name}"

    def list_files(self, folder: str) -> list[str]:
        entries = self.client.list_dir(f"{self.watch}/{folder}") or []
        return sorted(e["name"] for e in entries if e["type"] == "blob")

    def materialize(self, folder: str, name: str) -> Path:
        data = self.client.read_raw(self._rel(folder, name))
        dest = self.download_dir / folder
        dest.mkdir(parents=True, exist_ok=True)
        path = dest / name
        path.write_bytes(data)
        return path

    def save(self, folder: str, name: str, data: bytes, message: str) -> str:
        self.client.put_file(self._rel(folder, name), data, message)
        return self._rel(folder, name)


# --------------------------------------------------------------------------- #
# OpenCode solving
# --------------------------------------------------------------------------- #
def _model_id(model: str) -> str:
    return model.split("/", 1)[1] if "/" in model else model


def prepare_opencode_env(workroot: Path, cfg: Config) -> dict:
    """Write a key-free config and return an env for the OpenCode subprocess."""
    conf = workroot / "xdg-config" / "opencode"
    conf.mkdir(parents=True, exist_ok=True)
    model_id = _model_id(cfg.opencode_model)
    config = {
        "$schema": "https://opencode.ai/config.json",
        "model": cfg.opencode_model,
        "provider": {
            "tokenharbor": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "TokenHarbor",
                "options": {
                    "baseURL": cfg.opencode_base_url,
                    "apiKey": "{env:TOKENHARBOR_API_KEY}",
                },
                "models": {
                    model_id: {
                        "name": model_id,
                        "attachment": True,
                        "modalities": {"input": ["text", "image"], "output": ["text"]},
                    }
                },
            }
        },
    }
    (conf / "opencode.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "XDG_CONFIG_HOME": str(workroot / "xdg-config"),
            "XDG_DATA_HOME": str(workroot / "xdg-data"),
            "XDG_STATE_HOME": str(workroot / "xdg-state"),
            "XDG_CACHE_HOME": str(workroot / "cache"),
            "HOME": str(workroot),
        }
    )
    return env


def solve_folder(source, folder: str, cfg: Config, workroot: Path, opencode_env: dict | None) -> dict:
    """Run OpenCode over a task folder and return a result dict."""
    files = source.list_files(folder)
    images = sorted(f for f in files if Path(f).suffix.lower() in IMAGE_EXTS)
    prompt_name = next((f for f in files if f.lower() == "prompt.txt"), None)
    label = folder if source.is_local else f"{cfg.watch_path}/{folder}"

    result: dict = {
        "folder": label,
        "model": cfg.opencode_model,
        "images": images,
        "prompt_source": prompt_name or "default",
        "solved_at": utcnow(),
    }

    if not cfg.solve:
        result["error"] = "solving disabled"
        return result
    if not images:
        result["error"] = "no image files found in folder"
        return result
    if opencode_env is None:
        result["error"] = "opencode environment not prepared"
        return result

    prompt_text = DEFAULT_PROMPT
    prompt_is_default = True
    if prompt_name:
        try:
            candidate = source.materialize(folder, prompt_name).read_text(
                encoding="utf-8", errors="replace"
            ).strip()
            if candidate:
                prompt_text = candidate
                prompt_is_default = False
        except Exception as exc:  # noqa: BLE001
            log.warning("could not read %s: %s", prompt_name, exc)

    image_paths: list[Path] = []
    for name in images:
        try:
            image_paths.append(source.materialize(folder, name))
        except Exception as exc:  # noqa: BLE001
            log.warning("could not fetch %s: %s", name, exc)
    if not image_paths:
        result["error"] = "could not fetch any images"
        return result

    result["prompt"] = prompt_text
    send_prompt = prompt_text if prompt_is_default else prompt_text + FORMAT_INSTRUCTION
    run_dir = Path(tempfile.mkdtemp(dir=workroot, prefix="run-"))
    try:
        cmd = [str(cfg.opencode_bin), "run", "-m", cfg.opencode_model, send_prompt]
        for path in image_paths:
            cmd += ["--file", str(path)]
        log.info("running opencode for %s (%d image(s))", label, len(image_paths))
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(run_dir),
                env=opencode_env,
                capture_output=True,
                text=True,
                timeout=cfg.opencode_timeout,
            )
            result["response"] = clean_solution(proc.stdout)
            result["exit_code"] = proc.returncode
            if proc.returncode != 0:
                stderr = strip_ansi(proc.stderr or "").strip()
                result["error"] = stderr[-4000:] or f"opencode exited {proc.returncode}"
        except subprocess.TimeoutExpired:
            result["exit_code"] = None
            result["error"] = f"opencode timed out after {cfg.opencode_timeout}s"
        except Exception as exc:  # noqa: BLE001
            result["exit_code"] = None
            result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)

    return result


# --------------------------------------------------------------------------- #
# Core logic
# --------------------------------------------------------------------------- #
def detect_new(client, cfg: Config, state: State) -> list[str] | None:
    """Return names of newly-seen folders, or None if the watch path is missing."""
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
    return sorted(current - state.seen)


def folder_status(source, folder: str) -> dict:
    """Check whether a task folder is complete.

    A folder is ready only when ``n.txt`` exists, contains a positive integer N,
    and at least N image files are present. Returns a dict with a ``ready`` flag,
    a human-readable ``reason``, the parsed ``expected`` count and the images.
    """
    files = source.list_files(folder)
    images = sorted(f for f in files if Path(f).suffix.lower() in IMAGE_EXTS)
    if N_FILE not in files:
        return {"ready": False, "reason": "waiting for n.txt", "expected": None, "images": images}
    try:
        raw = source.materialize(folder, N_FILE).read_text(encoding="utf-8").strip()
        expected = int(raw)
    except (ValueError, OSError) as exc:
        return {"ready": False, "reason": f"invalid n.txt ({exc})", "expected": None, "images": images}
    if expected <= 0:
        return {"ready": False, "reason": f"n.txt is {expected}", "expected": expected, "images": images}
    if len(images) < expected:
        return {
            "ready": False,
            "reason": f"waiting for screenshots {len(images)}/{expected}",
            "expected": expected,
            "images": images,
        }
    return {
        "ready": True,
        "reason": f"{len(images)}/{expected} screenshots",
        "expected": expected,
        "images": images,
    }


def process_new_folders(source, new: list[str], cfg: Config, state: State,
                        workroot: Path, opencode_env: dict | None) -> None:
    for name in new:
        message = f"{cfg.watch_path}/{name}"

        # Gate on n.txt so we only solve once every screenshot has arrived.
        if cfg.solve:
            status = folder_status(source, name)
            if not status["ready"]:
                log.info("PENDING %s: %s", message, status["reason"])
                continue  # not marked seen -> re-checked on the next poll
            log.info("NEW FOLDER: %s (%s)", message, status["reason"])
            announce("New folder", message)
        else:
            log.info("NEW FOLDER: %s", message)
            announce("New folder", message)

        result: dict = {}
        if cfg.solve:
            try:
                result = solve_folder(source, name, cfg, workroot, opencode_env)
            except Exception as exc:  # noqa: BLE001
                log.exception("error while solving %s", message)
                result = {"error": f"{type(exc).__name__}: {exc}"}

            solution = (result.get("response") or "").strip()
            if not solution:
                solution = (result.get("error") or "No solution produced.").strip()
            payload = (solution + "\n").encode("utf-8")
            try:
                location = source.save(name, "response.json", payload,
                                       f"Add solution for {name}")
                log.info("saved %s", location)
                announce("Solved", f"{message} -> response.json")
            except Exception as exc:  # noqa: BLE001
                log.error("failed to save response.json for %s: %s", message, exc)

        state.seen.add(name)
        state.save(cfg.state_file)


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
    parser = argparse.ArgumentParser(description="Watch a folder for new task folders and solve them.")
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

    parser.add_argument("--opencode-bin", default=os.environ.get("OPENCODE_BIN", "tools/opencode/opencode"),
                        help="path to the OpenCode launcher/binary")
    parser.add_argument("--model", default=os.environ.get("OPENCODE_MODEL", "tokenharbor/deepseek-v4.1-flash:free"),
                        help="provider/model to use (default: tokenharbor/deepseek-v4.1-flash:free)")
    parser.add_argument("--opencode-base-url", default=os.environ.get("OPENCODE_BASE_URL", "https://tokenharbor.ai/v1"))
    parser.add_argument("--opencode-timeout", type=float, default=float(os.environ.get("OPENCODE_TIMEOUT", "600")))
    parser.add_argument("--solve", dest="solve", action="store_true", default=None,
                        help="force enabling OpenCode solving")
    parser.add_argument("--no-solve", dest="solve", action="store_false",
                        help="only detect/log folders, do not run OpenCode")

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

    opencode_bin = Path(args.opencode_bin).resolve()
    provider_key = os.environ.get("TOKENHARBOR_API_KEY")
    if args.solve is None:
        solve = opencode_bin.exists() and bool(provider_key)
    else:
        solve = args.solve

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
        solve=solve,
        opencode_bin=opencode_bin,
        opencode_model=args.model,
        opencode_base_url=args.opencode_base_url,
        opencode_timeout=args.opencode_timeout,
    )

    stop_event = threading.Event()

    def _handle(signum, _frame):
        log.info("received signal %s; shutting down gracefully", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    session = requests.Session()
    client = None if cfg.local_path else GitHubClient(cfg.repo, cfg.token, cfg.api_url, session)
    watch_client = LocalClient(cfg.local_path) if cfg.local_path else client
    state = State.load(cfg.state_file)

    workroot = Path(tempfile.mkdtemp(prefix="opencode-work-"))
    source = (LocalFolderSource(cfg.local_path) if cfg.local_path
              else GitHubFolderSource(client, cfg.watch_path, workroot / "downloads"))
    opencode_env = prepare_opencode_env(workroot, cfg) if cfg.solve else None

    if cfg.local_path:
        log.info("watching local dir %s (path arg %r is ignored)", cfg.local_path, cfg.watch_path)
    else:
        log.info("watching %s/%s via %s", cfg.repo, cfg.watch_path, cfg.api_url)
        if not cfg.token:
            log.warning("no token set — unauthenticated requests are limited to 60/hour")
    if cfg.solve:
        log.info("solving enabled: %s (model %s)", cfg.opencode_bin, cfg.opencode_model)
    else:
        log.warning("solving disabled (need opencode binary + TOKENHARBOR_API_KEY); folders will only be logged")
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
                new = detect_new(watch_client, cfg, state)
                if new is None:
                    pass
                elif new:
                    new_total += len(new)
                    process_new_folders(source, new, cfg, state, workroot, opencode_env)
                elif polls % cfg.heartbeat_every == 0:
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
        shutil.rmtree(workroot, ignore_errors=True)

    log.info("stopped after %d poll(s); %d new folder(s) found", polls, new_total)
    return 0


if __name__ == "__main__":
    sys.exit(main())