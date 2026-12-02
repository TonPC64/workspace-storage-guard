# Workspace Storage Guard

Reclaim Cargo development artifacts when your workspace volume runs low. Run the same guard on a schedule and before tool calls in Hermes Agent, Claude Code, GitHub Copilot CLI, and Codex. The hook waits for cleanup and blocks the tool call if free space stays below the minimum.

Requires macOS or Linux, Python 3.9+, Git, `pgrep`, and Cargo supporting `cargo clean --profile dev` and `build.build-dir`. The background job example uses macOS `launchd`.

## Set up the guard

Clone this repository to a trusted location and copy `config.example.json` to `${XDG_CONFIG_HOME:-$HOME/.config}/workspace-storage-guard/config.json`. Set `workspace` and list Cargo project directories relative to it. Opt in only where the entire `target/debug` tree is disposable. If Cargo is outside the hook's or scheduler's `PATH`, add a `cargo` key with the absolute executable path.

```sh
python3 storage_guard.py status
python3 storage_guard.py guard
python3 -m unittest -v
```

`status` prints free space and thresholds. `guard` starts cleanup below `min_free_gib` and tries allowlisted projects in order until it reaches `target_free_gib` or runs out of candidates. Tool calls can proceed once free space reaches the minimum and the cleanup lock is released.

Each candidate must have a real Cargo manifest and cache marker, an ignored `target/debug` directory on the workspace volume, and zero tracked files under that directory. The guard invokes Cargo with both output paths pinned to that project's `target`. Release, documentation, cross-compiled outputs, and package caches are outside the cleanup scope. Cleanup defers while Cargo, `rustc`, or `rustdoc` is running. A build started independently just after that process check can still race cleanup. Resume the blocked tool call after the build finishes or after freeing enough space another way.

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
