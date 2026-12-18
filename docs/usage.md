# Use Workspace Storage Guard

## Quick start with MCP

1. Set the workspace, free-space thresholds, and cleanup allowlists in your local config. [Config setup](setup.md#create-a-local-config)
2. Register the MCP server with `uvx` in Hermes Agent, Claude Code, GitHub Copilot CLI, or Codex. Your client installs the public PyPI package and launches it over stdio. [Client registration commands](setup.md#run-with-uvx) · [Switch an existing registration](setup.md#switch-an-existing-registration-to-uvx)
3. Start a new agent session and paste the `storage_status` prompt below. The reply should show the free space and both cleanup thresholds.

For the terminal examples, install the CLI from PyPI. The examples use your default config. For a custom config, add `--config /path/to/config.json` before the subcommand. [Install the CLI](setup.md#install-the-cli-with-uv)

## How cleanup works

Normal cleanup begins only when free space on the workspace volume is below `min_free_gib`. It tries the configured cleanup options in order, checking free space between candidates. It can stop before reaching the target if candidates are ineligible, actions fail, or the time limit is reached.

```mermaid
flowchart TD
    A[Manual request, configured hook,<br/>or scheduled check] --> B{Free space below<br/>the minimum?}
    B -- No --> C[No normal cleanup]
    B -- Yes --> D[Clean eligible Cargo debug outputs]
    D --> E[Clean eligible disposable workspace paths]
    E --> W[Clean enabled stale Git worktrees]
    W --> F[Clean enabled developer caches]
    F --> G[Clean enabled container resources]
    G --> H[Report outcome]
    D -.-> |Target reached| H
    E -.-> |Target reached| H
    W -.-> |Target reached| H
    F -.-> |Target reached| H
```

For example, with a **40 GiB minimum** and a **60 GiB target**, a normal check at 45 GiB takes no cleanup action. A check at 35 GiB starts cleanup and tries candidates until it reaches 60 GiB or cannot continue. The final free space depends on what is eligible and available to clean.

Only explicitly allowlisted workspace paths are candidates. Cargo and disposable paths have different eligibility checks, described under [why a directory was skipped](#check-why-a-directory-was-skipped). Cache and container cleanup must be enabled separately. Forced cleanup processes all eligible workspace outputs even above the target, while optional caches and containers are only cleaned below the target.

## Check free space

> Call `storage_status` on `workspace-storage-guard` and show my free space, cleanup threshold, and cleanup target.

The disk reading covers the volume that holds your configured workspace. If you enable memory checks, high-memory warnings include local process names and resident sizes. If you enable container checks, status also reports available storage data for the selected container runtime.

```sh
storage-guard status
```

## Find large directories

> Call `scan_storage` on `workspace-storage-guard` and list the largest directories in my workspace.

The tool reports up to 20 directories, ranked by disk usage, at most two levels below the workspace root by default. Set `depth` on `scan_storage` or `--depth` on the CLI to change the reported depth; 0 reports only the workspace itself. Totals include descendants even beyond the selected depth. The output includes local paths, which your client may include in its history or send to its model provider. Use the terminal command to view those paths locally.

```sh
storage-guard scan
storage-guard scan --depth 3
storage-guard suggest
```

Run `storage-guard suggest` to print ready-to-paste `cargo_projects` and `disposable_paths` candidates discovered in nested Git repositories that are not yet in your config.

In a terminal, the CLI shows elapsed time while the scan runs. It does not estimate percentage complete or time remaining.

### Find developer caches

> Call `scan_caches` on `workspace-storage-guard` and report developer cache disk usage.

The scan reports Go build and module caches, npm, pnpm, pip, uv and Homebrew caches, Cargo registry and Git caches, Playwright/`golangci-lint`/`goimports` caches, Codex and Claude desktop caches & storage (`$CODEX_HOME`, `$CLAUDE_CONFIG_DIR/projects`), and on macOS Xcode `DerivedData`, simulator caches, and removable unused simulator runtimes. It does not require cache cleanup to be enabled and does not delete anything. Missing tools, inaccessible directories, and timed-out measurements are reported as unavailable. Sizes may overlap and are not necessarily reclaimable. Local paths are included in the output and may be sent to your agent's model provider.

```sh
storage-guard scan-caches
```

## Reclaim storage

### Preview cleanup (dry run)

> Call `restore_storage` on `workspace-storage-guard` with `{"dry_run": true}` and report what would be cleaned and why any configured paths would be skipped.

Dry-run mode inspects configured Cargo projects, `disposable_paths`, enabled caches, and container runtimes without deleting files. It estimates eligible workspace output where sizes can be measured and reports skip reasons, even when free space currently meets `min_free_gib`. The result is a preview, not a guarantee: files and running processes can change before cleanup.

```sh
storage-guard guard --dry-run
```

Add `--force` to preview a forced cleanup. Caches and containers remain subject to the target threshold in either preview.

### Run normal cleanup

> Call `restore_storage` on `workspace-storage-guard` with `{"force": false}` and report what it did. Then call `storage_status` to show how much space is free.

When free space is below `min_free_gib`, the guard tries the Cargo allowlist first and then `disposable_paths`. It stops when it reaches `target_free_gib` or runs out of candidates, reporting each cleaned item and any skipped or failed candidates. If space remains below the minimum, it reports an error with the available details. When no cleanup is needed, the terminal command produces no result.

```sh
storage-guard guard
```

### Force cleanup

Review your allowlists first. Forced cleanup can remove every eligible directory, so you may need to rebuild outputs or reinstall dependencies afterward.

> Call `restore_storage` on `workspace-storage-guard` with `{"force": true}` to reclaim eligible generated files regardless of current free space.

```sh
storage-guard guard --force
```

Forced cleanup still uses the cleanup lock and the same eligibility checks. The free-space target still applies to global caches and container cleanup. With `"hook_mode": "enforce"`, use the MCP storage tools if the pre-tool hook blocks regular agent calls below the minimum.

## Optional cleanup outside the workspace

When workspace cleanup leaves the host below the target, the guard tries the names in `cache_cleanup` in order. It skips missing commands and gives each action a time limit. Caches may have to be rebuilt or downloaded the next time you use the tool.

Before cleaning Go, uv, npm, or pnpm caches, the guard checks process command lines for related work and skips the cleaner if work is active or the check fails. It also checks for Docker or Podman builds before container cleanup. Dry runs report these skips and, when available, the size of the Go, npm, or pnpm cache; its full size may not be reclaimable. These checks cannot detect every process or prevent work from starting after a check.

| Name | Action |
| --- | --- |
| `go-build` | Run `go clean -cache`. |
| `go-modules` | Run `go clean -modcache` when `GOMODCACHE` is a `pkg/mod` directory under `$HOME`. |
| `npm` | Run `npm cache clean --force`. |
| `pnpm-store` | Run `pnpm store prune` to remove unreferenced packages. |
| `pip` | Run `pip3 cache purge`. |
| `uv` | Run `uv cache clean` on the configured uv cache. |
| `homebrew` | Run `brew cleanup -s --prune=7`. Homebrew can also remove old installed versions. |
| `playwright` | Clear `ms-playwright` and `ms-playwright-mcp` in the user cache directory when Playwright is idle. |
| `golangci-lint` | Clear `golangci-lint` in the user cache directory when `golangci-lint` is idle. |
| `goimports` | Clear `goimports` in the user cache directory. |
| `codex-desktop` | Clear Codex desktop Chromium caches (`Cache`, `Code Cache`, `GPUCache`, `DawnGraphiteCache`) on macOS when ChatGPT/Codex are idle. |
| `claude-desktop` | Clear Claude desktop Chromium caches (`Cache`, `Code Cache`, `GPUCache`, `DawnGraphiteCache`) when Claude is idle. |
| `xcode-derived-data` | Clear the standard `~/Library/Developer/Xcode/DerivedData` cache on the workspace volume after Xcode and Swift builds exit and its contents have gone 24 hours without changes. |
| `xcode-simulator-caches` | Clear `~/Library/Developer/CoreSimulator/Caches` on the workspace volume after Xcode and Simulator exit. |
| `xcode-unused-runtimes` | Remove Xcode simulator runtime images marked deletable with zero attached devices after running `xcrun simctl runtime delete --dry-run` and confirming Xcode/Simulator are idle. |
| `xcode-unavailable-simulators` | Run `xcrun simctl delete unavailable` to delete unavailable simulator devices and their data. Enable this separately from DerivedData cleanup. |

Add `"uv"` to your `cache_cleanup` array to enable it. The guard requires a valid cache tag and skips this action when it is running from the uv cache it would clear. Clearing a cache can interrupt other running `uvx` tools or break environments installed with uv's `symlink` link mode. For scheduled cleanup, use a persistent guard installation and give long-running `uvx` servers a separate cache with `uvx --cache-dir /path/to/server-cache ...`. [uv cache documentation](https://docs.astral.sh/uv/concepts/cache/)

### Container runtimes

Set `"containers": {"enabled": true, "runtime": "docker"}` to use the active local Docker context, or set `"runtime": "podman"` to use native Podman. Docker contexts must point to a Unix socket. The guard skips remote connections and environment overrides such as `DOCKER_HOST`, `CONTAINER_HOST`, and `CONTAINER_CONNECTION` for the respective engines. On macOS, Podman requires exactly one running local machine. On Linux, it uses the local Podman store.

After workspace and cache cleanup, the guard prunes dangling images and, on Docker-compatible engines, unused build cache. With `containers.prune_stopped`, it also prunes stopped containers created more than 24 hours ago, discarding their writable layers. With `containers.prune_test_images`, it also removes `pre-commit-integration-*-test` images older than 24 hours. Named and anonymous volumes are preserved.

| Runtime | Status and host disk reclamation |
| --- | --- |
| Rancher Desktop in Docker (Moby) mode | Uses `rdctl shell` to check guest disk usage and detect read-only mounts. Can trim a verified writable ext4 data mount. Looks for `rdctl` on `PATH` and in `~/.rd/bin`. |
| Colima in Docker mode | Uses the active Colima profile's socket and `colima ssh` for guest disk usage, read-only detection, and verified ext4 trim. |
| Docker Desktop | Shows engine usage and allocated space for the default `Docker.raw` on macOS, when accessible. Docker Desktop reclaims host space after images are removed. For manual reclamation, see the [Docker Desktop storage FAQ](https://docs.docker.com/desktop/troubleshoot-and-support/faqs/macfaqs/#where-does-docker-desktop-store-linux-containers-and-images). |
| OrbStack | Shows engine usage and allocated space for the default sparse `data.img` on macOS, when accessible. [OrbStack reclaims host space automatically](https://docs.orbstack.dev/faq#why-is-there-an-8-tb-data-file). |
| Podman | On macOS, checks disk usage and read-only state on the running machine. Can trim a verified writable ext4 data mount. Other filesystems and local Linux installs use their own space reclamation. |
| Kiri | Uses `kiri storage status` for macOS disk usage. If free space is still below the target after pruning, runs `kiri storage reclaim` against the same socket. [Kiri storage docs](https://docs.runkiri.com/docker/storage/) |
| Other local Docker setups | Shows engine usage with `docker system df`. |

For Docker Desktop, OrbStack, and Kiri, a read-only warning depends on an explicit filesystem error from the runtime. If the guard detects a read-only store, it skips any remaining container cleanup. Free space on the host, restart the affected VM, then retry.

## Check why a directory was skipped

Run `guard --dry-run` or call `restore_storage` with `{"dry_run": true}` to see the specific skip reason for each configured path:

- Check that the directory is on an allowlist and on the workspace volume. Cleanup requires a Git-ignored directory with zero tracked files inside and a path free of symlinks.
- For Cargo cleanup, check for a Cargo manifest and cache marker. Let running Cargo, `rustc`, and `rustdoc` processes finish. Cargo cleanup targets `target/debug` and preserves release, documentation, and cross-compiled outputs.
- For `disposable_paths`, wait until the directory and its contents have gone 24 hours without changes. The guard skips directories with nested Git metadata or a process owned by you whose working directory is inside the checkout. To clean a listed checkout, leave that checkout in your shells and agent sessions before retrying.

A process can reopen generated files after the guard checks them or use them from another directory. Add directories to your allowlist only if you can recreate their entire contents.

## Check the MCP connection

Start a fresh session after adding or switching the server. Ask your agent to call `storage_status`. If you need to check the registration, use the command for your client.

- **Hermes Agent.** Run `hermes mcp test workspace-storage-guard` and look for **Connected** and four tools.
- **Claude Code.** Run `claude mcp get workspace-storage-guard` and look for **Connected**. The output also shows the command and arguments.
- **GitHub Copilot CLI.** Run `/mcp get workspace-storage-guard` inside the session and look for four tools.
- **Codex.** Run `codex mcp get workspace-storage-guard` to inspect the saved command and arguments. The `storage_status` call verifies the live connection.
