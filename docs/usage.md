# Use Workspace Storage Guard

Follow the [setup guide](setup.md) to configure the guard and register the MCP server.

## Check free space

In Hermes Agent, Claude Code, GitHub Copilot CLI, or Codex, ask the agent to call `storage_status` on `workspace-storage-guard`. It reports free space on the volume that holds your workspace, the threshold that starts cleanup, and the cleanup target.

From the repository root, run the equivalent terminal command.

```sh
python3 storage_guard.py status
```

## Find large directories

Ask the agent to run `scan_storage`. The tool reports up to 20 directories, ranked by disk usage, at most two levels below the workspace root. Totals include descendants. The output includes local paths, which your client may include in its history or send to its model provider. Use the terminal command to view those paths locally.

```sh
python3 storage_guard.py scan
```

## Reclaim storage

Ask the agent to run `restore_storage` on `workspace-storage-guard`. When free space is below `min_free_gib`, the guard tries the Cargo allowlist first and then `disposable_paths`. It stops when it reaches `target_free_gib` or runs out of candidates. The terminal command is `python3 storage_guard.py guard`.

Before forcing cleanup, review your allowlists. The guard can remove every eligible directory on them, so you may need to rebuild outputs or reinstall dependencies afterward. Ask the agent to call `restore_storage` with `{"force": true}` to clean up regardless of free space.

```sh
python3 storage_guard.py guard --force
```

Forced cleanup still uses the cleanup lock and the same eligibility checks. Scheduled runs and hooks use the configured thresholds. If the guard hook blocks regular agent calls because the volume is still below the minimum, use the three MCP storage tools to inspect or reclaim space.

## Check why a directory was skipped

- Check that the directory is on an allowlist and on the workspace volume. Cleanup requires a Git-ignored directory with zero tracked files inside and a path free of symlinks.
- For Cargo cleanup, check for a Cargo manifest and cache marker. Let running Cargo, `rustc`, and `rustdoc` processes finish. Cargo cleanup targets `target/debug` and preserves release, documentation, and cross-compiled outputs.
- For `disposable_paths`, wait until the directory and its contents have gone 24 hours without changes. The guard skips directories with nested Git metadata or a process owned by you whose working directory is inside the checkout. To clean a listed checkout, leave that checkout in your shells and agent sessions before retrying. Use the absolute script path if you run the CLI from elsewhere.

A process can reopen generated files after the guard checks them or use them from another directory. Add directories to your allowlist only if you can recreate their entire contents.

## Check the MCP connection

Start a fresh session after adding the server. In Hermes, run `hermes mcp test workspace-storage-guard`. In Claude Code, run `claude mcp get workspace-storage-guard` and look for **Connected**. In Copilot CLI, run `/mcp get workspace-storage-guard` inside the session to see the live state. In Codex, run `codex mcp get workspace-storage-guard` to check the saved entry, then ask the agent to call `storage_status`.
