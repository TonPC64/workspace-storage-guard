# Use Workspace Storage Guard

## Quick start with MCP

1. Set the workspace, free-space thresholds, and cleanup allowlists in your local config. [Config setup](setup.md#create-a-local-config)
2. Register the MCP server with `uvx` in Hermes Agent, Claude Code, GitHub Copilot CLI, or Codex. Your client installs the public PyPI package and launches it over stdio. [Client registration commands](setup.md#run-with-uvx) · [Switch an existing registration](setup.md#switch-an-existing-registration-to-uvx)
3. Start a new agent session and paste the `storage_status` prompt below. The reply should show the free space and both cleanup thresholds.

The terminal examples below run from the repository root and use your default config. For a config at a different path, put `--config /path/to/config.json` before the subcommand.

## Check free space

> Call `storage_status` on `workspace-storage-guard` and show my free space, cleanup threshold, and cleanup target.

The disk reading covers the volume that holds your configured workspace. If you enable memory checks, high-memory warnings include local process names and resident sizes. If you enable container checks, status also reports available Docker storage data.

```sh
python3 storage_guard.py status
```

## Find large directories

> Call `scan_storage` on `workspace-storage-guard` and list the largest directories in my workspace.

The tool reports up to 20 directories, ranked by disk usage, at most two levels below the workspace root. Totals include descendants. The output includes local paths, which your client may include in its history or send to its model provider. Use the terminal command to view those paths locally.

```sh
python3 storage_guard.py scan
```

## Reclaim storage

> Call `restore_storage` on `workspace-storage-guard` with `{"force": false}` and report what it did. Then call `storage_status` to show how much space is free.

When free space is below `min_free_gib`, the guard tries the Cargo allowlist first and then `disposable_paths`. It stops when it reaches `target_free_gib` or runs out of candidates.

```sh
python3 storage_guard.py guard
```

### Force cleanup

Review your allowlists first. Forced cleanup can remove every eligible directory, so you may need to rebuild outputs or reinstall dependencies afterward.

> Call `restore_storage` on `workspace-storage-guard` with `{"force": true}` to reclaim eligible generated files regardless of current free space.

```sh
python3 storage_guard.py guard --force
```

Forced cleanup still uses the cleanup lock and the same eligibility checks. The free-space target still applies to global caches and container cleanup. With `"hook_mode": "enforce"`, use the three MCP storage tools if the pre-tool hook blocks regular agent calls below the minimum.

## Optional cleanup outside the workspace

When workspace cleanup leaves the host below the target, the guard tries the names in `cache_cleanup` in order. It skips missing commands and gives each action a time limit. Caches may have to be rebuilt or downloaded the next time you use the tool.

| Name | Action |
| --- | --- |
| `go-build` | Run `go clean -cache`. |
| `npm` | Run `npm cache clean --force`. |
| `pnpm-store` | Run `pnpm store prune` to remove unreferenced packages. |
| `pip` | Run `pip3 cache purge`. |
| `homebrew` | Run `brew cleanup -s --prune=7`. Homebrew can also remove old installed versions. |
| `xcode-derived-data` | Clear the standard `~/Library/Developer/Xcode/DerivedData` cache on the workspace volume after Xcode and Swift builds exit and its contents have gone 24 hours without changes. Simulator devices are preserved. |

With `containers.enabled`, the guard inspects the active Docker context and uses its verified Unix socket. A stopped daemon, a remote context, or a `DOCKER_HOST` override is skipped. After workspace and cache cleanup, the guard can prune dangling images and unused build cache. With `containers.prune_stopped`, it also prunes stopped containers created more than 24 hours ago, discarding their writable layers. Docker volumes are preserved.

Rancher Desktop in Docker mode and Colima with standard Docker socket paths support guest filesystem usage and read-only checks. After pruning, the guard can issue `fstrim` on a verified writable ext4 data mount. If the VM disk is read-only, free space on the host and restart the VM before retrying. Docker Desktop, OrbStack, and other local Docker setups use Docker's usage summary and the runtime's own host space reclamation.

## Check why a directory was skipped

- Check that the directory is on an allowlist and on the workspace volume. Cleanup requires a Git-ignored directory with zero tracked files inside and a path free of symlinks.
- For Cargo cleanup, check for a Cargo manifest and cache marker. Let running Cargo, `rustc`, and `rustdoc` processes finish. Cargo cleanup targets `target/debug` and preserves release, documentation, and cross-compiled outputs.
- For `disposable_paths`, wait until the directory and its contents have gone 24 hours without changes. The guard skips directories with nested Git metadata or a process owned by you whose working directory is inside the checkout. To clean a listed checkout, leave that checkout in your shells and agent sessions before retrying. Use the absolute script path if you run the CLI from elsewhere.

A process can reopen generated files after the guard checks them or use them from another directory. Add directories to your allowlist only if you can recreate their entire contents.

## Check the MCP connection

Start a fresh session after adding or switching the server. Ask your agent to call `storage_status`. If you need to check the registration, use the command for your client.

- **Hermes Agent.** Run `hermes mcp test workspace-storage-guard` and look for **Connected** and three tools.
- **Claude Code.** Run `claude mcp get workspace-storage-guard` and look for **Connected**. The output also shows the command and arguments.
- **GitHub Copilot CLI.** Run `/mcp get workspace-storage-guard` inside the session and look for three tools.
- **Codex.** Run `codex mcp get workspace-storage-guard` to inspect the saved command and arguments. The `storage_status` call verifies the live connection.
