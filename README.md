# Workspace Storage Guard

See what takes up space in your workspace and reclaim generated files when its volume runs low. Run the same guard on a schedule and before tool calls in Hermes Agent, Claude Code, GitHub Copilot CLI, and Codex. The hook waits for cleanup and blocks the tool call if free space stays below the minimum.

Requires macOS or Linux, Python 3.9+ and Git. `disposable_paths` uses `lsof` and `find`. Cargo cleanup uses `pgrep` and Cargo supporting `cargo clean --profile dev` and `build.build-dir`. The scheduler example uses macOS `launchd`.

## Set up the guard

Clone this repository to a trusted location and copy `config.example.json` to `${XDG_CONFIG_HOME:-$HOME/.config}/workspace-storage-guard/config.json`. Set `workspace` and configure exact paths relative to it. Both allowlists are optional.

- `cargo_projects` takes Cargo project directories whose entire `target/debug` tree is disposable. Add a `cargo` key with the absolute executable path if your hooks or scheduler need it.
- `disposable_paths` takes generated directories you can recreate, such as `node_modules` with a lockfile, Next.js `.next`, Swift `.build`, or a project-local package cache. Listing a directory opts its entire tree into deletion. After cleanup, reinstall dependencies with your package manager or rebuild the output as needed.

```sh
python3 storage_guard.py status
python3 storage_guard.py scan
python3 storage_guard.py guard
python3 storage_guard.py guard --force
python3 -m unittest -v
```

`scan` reports free space on the workspace volume and the largest directory totals, grouped up to two levels deep. Directory totals include their descendants. `guard` starts cleanup below `min_free_gib` and tries Cargo projects, then other listed paths, until it reaches `target_free_gib` or runs out of candidates. Tool calls can proceed once free space reaches the minimum and the cleanup lock is released.

Run `guard --force` to clean all eligible configured directories regardless of free space. This one-time run still applies the cleanup checks below. Scheduled runs and hooks continue to use the configured thresholds.

Cleanup requires a Git-ignored directory on the workspace volume with zero tracked files under it and a path free of symlinks. Cargo cleanup also checks for a manifest and cache marker, pins both Cargo output paths, and defers while Cargo, `rustc`, or `rustdoc` is running. It preserves release, documentation, and cross-compiled outputs.

For `disposable_paths`, cleanup also checks for nested Git metadata, changes in the past 24 hours, and running processes owned by your user with a working directory inside the checkout. It stays on the workspace volume and skips symlink targets. Run `guard` from outside the checkout if you want to clean its outputs. A process using the files from another directory or starting just after the check can still race cleanup, so list directories whose loss is acceptable.

## Connect the local MCP server

From the repository root, use Python 3.10+ to install the optional MCP dependency in a virtual environment. Keep your config JSON outside the repository.

```sh
mcp_venv="$HOME/.local/share/workspace-storage-guard/mcp-venv"
python3 -m venv "$mcp_venv"
mcp_python="$mcp_venv/bin/python"
"$mcp_python" -m pip install -r requirements-mcp.txt
mcp_server="$PWD/mcp_server.py"
guard_config="${XDG_CONFIG_HOME:-$HOME/.config}/workspace-storage-guard/config.json"
```

Run the registration commands for the clients you use. In Hermes, enable the three tools when prompted. For Codex, add `tool_timeout_sec = 300` to the generated `[mcp_servers.workspace-storage-guard]` section in your Codex config.

```sh
hermes mcp add workspace-storage-guard --command "$mcp_python" --args "$mcp_server" --config "$guard_config"
claude mcp add --scope user --transport stdio workspace-storage-guard -- "$mcp_python" "$mcp_server" --config "$guard_config"
copilot mcp add --timeout 300000 workspace-storage-guard -- "$mcp_python" "$mcp_server" --config "$guard_config"
codex mcp add workspace-storage-guard -- "$mcp_python" "$mcp_server" --config "$guard_config"
```

Start a fresh session. The client starts the server over stdio. The macOS LaunchAgent runs scheduled cleanup independently.

| Tool | Use |
| --- | --- |
| `storage_status` | Check available space and cleanup thresholds. |
| `scan_storage` | Show the largest directories in the configured workspace. |
| `restore_storage` | Reclaim eligible generated files when free space is below the minimum. Pass `force: true` to reclaim all eligible configured output regardless of free space. |

Ask the agent to “Run Workspace Storage Guard with `restore_storage(force=true)`” to force a cleanup. Forced cleanup still applies the allowlist, eligibility checks, and cleanup lock. The guard hook lets these three MCP calls through so you can diagnose low storage and run cleanup while other calls are blocked. Scan results include local directory paths, which the calling client may include in its conversation history or send to its model provider. Run `"$mcp_python" -m unittest -v` to run the CLI and MCP tests.

## Connect agent hooks

Replace `/absolute/path/to/python3` and `/absolute/path/to/storage_guard.py` with your actual paths. Quote each path in the command if it contains spaces. Add `--config /absolute/path/to/config.json` before `hook` if the agent runs with a different config home. Merge the entries into existing settings and retain any current hooks.

### Hermes Agent

Add the following to `~/.hermes/config.yaml`. Launch Hermes interactively and approve the displayed command. Run `hermes hooks test pre_tool_call --for-tool terminal` to exercise the hook.

```yaml
hooks:
  pre_tool_call:
    - command: '/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook hermes'
      timeout: 300
      fail_closed: true
```

### Claude Code

Merge into `~/.claude/settings.json` and start a fresh session. [Claude Code hooks](https://code.claude.com/docs/en/hooks)

```json
{
  "hooks": {
    "PreToolUse": [{
      "hooks": [{"type": "command", "command": "/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook claude", "timeout": 300}]
    }]
  }
}
```

### GitHub Copilot CLI

Save as `~/.copilot/hooks/workspace-storage-guard.json` and start a fresh session. Run `copilot help hooks` to check the hook format for your version.

```json
{
  "version": 1,
  "hooks": {
    "preToolUse": [{"type": "command", "bash": "/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook copilot", "timeoutSec": 300}]
  }
}
```

### Codex

Merge into `~/.codex/hooks.json`. In a new Codex session, open `/hooks`, review the command, and trust it. Codex dispatches `PreToolUse` for supported calls such as shell execution and `apply_patch`. [Codex hooks](https://learn.chatgpt.com/docs/hooks)

```json
{
  "hooks": {
    "PreToolUse": [{
      "hooks": [{"type": "command", "command": "/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook codex", "timeout": 300}]
    }]
  }
}
```

## Schedule background checks on macOS

Save the following as `~/Library/LaunchAgents/io.github.workspace-storage-guard.plist`. Replace the two paths and configure `cargo` in your JSON if the job needs a custom executable. `background` skips a run when another guard holds the cleanup lock.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>io.github.workspace-storage-guard</string>
  <key>ProgramArguments</key>
  <array>
    <string>/absolute/path/to/python3</string>
    <string>/absolute/path/to/storage_guard.py</string>
    <string>background</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>StartInterval</key>
  <integer>300</integer>
</dict>
</plist>
```

```sh
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/io.github.workspace-storage-guard.plist"
launchctl print "gui/$(id -u)/io.github.workspace-storage-guard"
```

To uninstall, remove the hook entries you added and run `launchctl bootout "gui/$(id -u)/io.github.workspace-storage-guard"` before deleting the plist. On Linux, schedule `python3 /absolute/path/to/storage_guard.py background` with your user scheduler.
