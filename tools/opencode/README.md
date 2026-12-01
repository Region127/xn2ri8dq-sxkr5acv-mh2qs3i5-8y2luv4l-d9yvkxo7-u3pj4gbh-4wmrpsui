# tools/opencode

A pinned, portable copy of the standalone **OpenCode** CLI (`opencode --version`
→ `1.19.6`), ready to run on Linux x86_64 / GitHub Actions Ubuntu runners with
**no** Node.js, npm, bun, or package manager.

The raw executable is ~206 MiB, above GitHub's 100 MiB per-file limit, so the
repository stores the official **compressed release asset** instead (76 MiB).
The archive keeps the binary's executable bit, so extracting restores the
correct permissions.

| File | Purpose |
| --- | --- |
| `opencode-linux-x64-v1.19.6.tar.gz` | Official asset from the v1.19.6 release |
| `VERSION` | Pinned version, source URL, SHA-256, sizes |
| `opencode` | Launcher: extracts to cache on first use, then execs |

## Usage

```sh
./tools/opencode/opencode --version    # -> 1.19.6
./tools/opencode/opencode --help
```

The launcher extracts the binary once to
`${XDG_CACHE_HOME:-$HOME/.cache}/opencode-standalone/` and reuses it.

## Manual extraction

```sh
tar -xzf tools/opencode/opencode-linux-x64-v1.19.6.tar.gz -C /some/dir
chmod +x /some/dir/opencode
/some/dir/opencode --version
```

## Provenance

- Source: https://github.com/anomalyco/opencode/releases/tag/v1.19.6
  (the project moved from `sst/opencode` to `anomalyco/opencode`)
- Asset: `opencode-linux-x64.tar.gz`
- SHA-256: `47734e08968b30cc22a0bffb6d9feeed76ad4aa743213a12122040392d09a057`

Verify the archive before use:

```sh
sha256sum -c <<< "47734e08968b30cc22a0bffb6d9feeed76ad4aa743213a12122040392d09a057  tools/opencode/opencode-linux-x64-v1.19.6.tar.gz"
```