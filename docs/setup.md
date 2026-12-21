# Set up Workspace Storage Guard

Install uv on macOS or Linux. The public package requires Python 3.10 or newer, which uv can download. Run the commands in a terminal where `uv` and `uvx` are on your `PATH`. [Install uv](https://docs.astral.sh/uv/getting-started/installation/) · [Workspace Storage Guard on PyPI](https://pypi.org/project/workspace-storage-guard/)

Use `uvx` to run the MCP server in your agent. Use `uv tool install` for a persistent CLI that hooks and background jobs can run. Both use the same local config.

## Create a local config

```sh
guard_config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/workspace-storage-guard"
guard_config="$guard_config_dir/config.json"
mkdir -p "$guard_config_dir"
if [ ! -e "$guard_config" ]; then
	cat > "$guard_config" <<'JSON'
{
	"workspace": "/absolute/path/to/your/workspace",
	"min_free_gib": 40,
	"target_free_gib": 60,
	"cargo_projects": [],
	"disposable_paths": []
}
JSON
fi
```

Edit the local `config.json`. Set `workspace` to the directory to scan. Set `min_free_gib` and `target_free_gib` to positive integers, with the target equal to or higher than the minimum. The minimum starts cleanup, and the target tells the guard when to stop trying new candidates.

To enable workspace cleanup, install Git and add exact paths relative to `workspace` to either allowlist.

- `cargo_projects` lists Cargo project directories whose `target/debug` trees you can rebuild. Install `pgrep` and a Cargo version that supports `cargo clean --profile dev` and `build.build-dir`. Set `cargo` to an absolute executable path if you need a specific Cargo binary.
- `disposable_paths` lists directories you can recreate in full, such as Next.js `.next`, Swift `.build`, or `node_modules` in a project with a lockfile. Install `lsof` and `find`.

### Enable optional checks and cleanup

| Setting | Default | Behavior |
| --- | --- | --- |
| `hook_mode` | `"advisory"` | Schedules background cleanup when space is low and lets the tool call proceed. Use `"enforce"` to make pre-tool hooks wait for recovery and block the call if recovery fails. Config errors let the call proceed in either mode. |
| `worktree_cleanup` | `{"enabled": false, "roots": [], "force_idle_days": null}` | Opts in to non-forced `git worktree remove` for clean, unlocked, idle linked worktrees. When `roots` is empty, scans `$CODEX_HOME/worktrees` (`~/.codex/worktrees`) and `<workspace>/*/.claude/worktrees`. Set `force_idle_days` (positive integer) to allow `git worktree remove --force` on dirty/ignored worktrees idle for that many days while still protecting locked, in-use, and unreferenced detached checkouts. |
| `cache_cleanup` | `[]` | Lists global developer caches to clean after workspace cleanup, in the order given. |
| `containers.enabled` | `false` | Adds local container storage to status and allows cleanup of dangling images under disk pressure. Docker-compatible engines also prune unused build cache. |
| `containers.runtime` | `"docker"` | Uses the active local Docker context. Set to `"podman"` to use the native Podman CLI. |
| `containers.prune_stopped` | `false` | Also prunes stopped containers created more than 24 hours ago. This deletes their writable layers. |
| `containers.prune_test_images` | `false` | Also removes `pre-commit-integration-*-test` images older than 24 hours that are not used by a container. |
| `max_mem_used_pct` | `null` | Set an integer from 1 to 100 to warn when memory use exceeds that percentage. The guard reports the five largest processes by resident memory. |
| `notify` | `false` | Sends desktop notifications with cleanup results for manual restores, background cleanup, and enforcing hooks, and warnings for low disk space or high memory use. Results can include local paths and error details. Requires a graphical user session and `notify-send` on Linux. |
| `notify_cooldown_min` | `30` | Minimum time between background and enforcing hook notifications; manual restore notifications are not rate-limited. |

The guard resolves optional command-line tools from its own `PATH`. If you use a scheduler, include the directories where you installed those tools in the scheduler's environment. [Cleanup scope and container support](usage.md#optional-cleanup-outside-the-workspace)

After enabling `notify` and installing a CLI with this command, send a test notification without running cleanup:

```sh
storage-guard test-notification
```

The command reports whether the notification was submitted; macOS or Linux notification settings can still prevent it from appearing. On macOS, check notifications for Script Editor and the settings for screen sharing or mirroring. With a checkout, run `"$mcp_python" -I "$PWD/storage_guard.py" test-notification` from the repository root after [setting up the virtual environment](#run-from-a-checkout).

## Register the local MCP server

### Run with uvx

Run the registration command for each client you use. In Hermes, enable all four tools when prompted.

```sh
uvx_bin="$(command -v uvx)"
guard_index='https://pypi.org/simple'
guard_package='workspace-storage-guard@0.5.16'
guard_config="${XDG_CONFIG_HOME:-$HOME/.config}/workspace-storage-guard/config.json"

hermes mcp add workspace-storage-guard --command "$uvx_bin" --args \
	--default-index "$guard_index" "$guard_package" --config "$guard_config"
claude mcp add --scope user --transport stdio workspace-storage-guard -- "$uvx_bin" \
	--default-index "$guard_index" "$guard_package" --config "$guard_config"
copilot mcp add --timeout 300000 workspace-storage-guard -- "$uvx_bin" \
	--default-index "$guard_index" "$guard_package" --config "$guard_config"
codex mcp add workspace-storage-guard -- "$uvx_bin" \
	--default-index "$guard_index" "$guard_package" --config "$guard_config"
```

The first launch needs access to PyPI to download the server and its dependencies. [Verify the connection](#verify-the-connection)

If you enable scheduled uv cache cleanup, add `--cache-dir` and an absolute directory dedicated to Storage Guard MCP before the package name. All your Storage Guard MCP clients can share that directory. [Optional cache cleanup](usage.md#optional-cleanup-outside-the-workspace)

### Switch an existing registration to uvx

Run `command -v uvx` to get the executable's absolute path. Find the existing `workspace-storage-guard` entry in your client's user config. These are the default locations on macOS.

| Client | User config | Entry |
| --- | --- | --- |
| Hermes Agent | `~/.hermes/config.yaml` | `mcp_servers.workspace-storage-guard` |
| Claude Code | `~/.claude.json` | `mcpServers.workspace-storage-guard` |
| GitHub Copilot CLI | `~/.copilot/mcp-config.json` | `mcpServers.workspace-storage-guard` |
| Codex | `~/.codex/config.toml` | `[mcp_servers.workspace-storage-guard]` |
| Antigravity (`agy`) | `~/.gemini/config/mcp_config.json` | `mcpServers.workspace-storage-guard` |

Set `command` to the absolute `uvx` path. Use the following arguments and keep your existing config path, tool selection, and timeouts. You can omit `--config` and its value when the client uses the default config location.

```json
[
	"--default-index",
	"https://pypi.org/simple",
	"workspace-storage-guard@0.5.16",
	"--config",
	"/path/to/config.json"
]
```

Start a fresh session after editing the registration.

### Verify the connection

For Codex, add `tool_timeout_sec = 300` under the generated `[mcp_servers.workspace-storage-guard]` section in your Codex config.

Call `storage_status` on `workspace-storage-guard` in a fresh agent session. Look for the free-space reading and both cleanup thresholds.

## Install the CLI with uv

Install the public package if you want terminal commands, agent hooks, or scheduled checks. Run the read-only `status` command to check your config.

```sh
uv tool install --default-index https://pypi.org/simple 'workspace-storage-guard==0.5.16'
guard_python="$(uv tool dir)/workspace-storage-guard/bin/python"
storage-guard status
```

The `storage-guard` executable provides terminal commands; `workspace-storage-guard` starts the MCP server over stdio. To use a custom config, add `--config /path/to/config.json` before the subcommand. The `guard_python` path is used by the hook and LaunchAgent examples below.

To upgrade, repeat `uv tool install` with `--force` and the new version. Update the `@` version in each MCP registration and start a fresh agent session.

## Connect agent hooks

Use the persistent CLI installation for hooks. Replace `/absolute/path/to/guard-python` with the value of `guard_python` from the CLI installation step. Add `--config /absolute/path/to/config.json` before `hook` if the agent uses a different config location. Merge the entries into your existing settings.

Advisory hooks check free space at most every ten seconds per event. When space is low, a hook requests detached cleanup and returns immediately. It tells the agent to continue work that needs little space and check storage before large downloads, builds, or installs. If recovery fails, it reports the reason and suggests retrying normal recovery only after the conditions change. The session-start hooks report disk and optional memory status when a session starts. Enforcement applies to pre-tool hooks and can wait up to four minutes for cleanup.

After hook-requested background cleanup, the next supported hook sends its result to the agent once, including skipped actions and errors, even during the check cooldown. Claude and Codex receive it at session start or pre-tool use, Copilot at session start or post-tool use, Hermes at the model hook, and Antigravity at session start or `PreInvocation`. A result expires after one hour and is limited to 8 KiB. Sessions for the same client with configs in the same directory share one pending result; another session can receive it, and a newer result can replace it. Results can contain local paths and errors that may be sent to the model provider. Scheduled background checks do not send results to agent hooks, and a background check that does no cleanup produces no result.

### Hermes Agent

Add the following to `~/.hermes/config.yaml`. Approve both commands when Hermes prompts you. The `pre_llm_call` hook adds warnings to the model context. Run `hermes hooks test pre_tool_call --for-tool terminal` and `hermes hooks test pre_llm_call` to exercise the hooks.

```yaml
hooks:
  pre_tool_call:
    - command: "'/absolute/path/to/guard-python' -I -m storage_guard hook hermes"
      timeout: 300
  pre_llm_call:
    - command: "'/absolute/path/to/guard-python' -I -m storage_guard hook hermes --event model"
```

Leave Hermes's default fail-open hook behavior for advisory use. To make Hermes enforce recovery, use both `"hook_mode": "enforce"` in Storage Guard and `fail_closed: true` for the `pre_tool_call` entry.

### Claude Code

Merge into `~/.claude/settings.json` and start a fresh session. [Claude Code hooks](https://code.claude.com/docs/en/hooks)

```json
{
  "hooks": {
    "SessionStart": [{
      "hooks": [{"type": "command", "command": "'/absolute/path/to/guard-python' -I -m storage_guard hook claude --event session-start", "timeout": 10}]
    }],
    "PreToolUse": [{
      "hooks": [{"type": "command", "command": "'/absolute/path/to/guard-python' -I -m storage_guard hook claude", "timeout": 300}]
    }]
  }
}
```

### GitHub Copilot CLI

Save as `~/.copilot/hooks/workspace-storage-guard.json` and start a fresh session. The pre-tool hook requests cleanup. Session-start and post-tool hooks add status or warnings to the model context. [Copilot hook reference](https://docs.github.com/en/copilot/reference/hooks-configuration)

```json
{
  "version": 1,
  "hooks": {
    "sessionStart": [{"type": "command", "bash": "'/absolute/path/to/guard-python' -I -m storage_guard hook copilot --event session-start", "timeoutSec": 10}],
    "preToolUse": [{"type": "command", "bash": "'/absolute/path/to/guard-python' -I -m storage_guard hook copilot", "timeoutSec": 300}],
    "postToolUse": [{"type": "command", "bash": "'/absolute/path/to/guard-python' -I -m storage_guard hook copilot --event post-tool", "timeoutSec": 10}]
  }
}
```

### Codex

Merge into `~/.codex/hooks.json`. In a new Codex session, open `/hooks`, review the command, and trust it. Codex dispatches `PreToolUse` for supported calls such as shell execution and `apply_patch`. [Codex hooks](https://learn.chatgpt.com/docs/hooks)

```json
{
  "hooks": {
    "SessionStart": [{
      "hooks": [{"type": "command", "command": "'/absolute/path/to/guard-python' -I -m storage_guard hook codex --event session-start", "timeout": 10}]
    }],
    "PreToolUse": [{
      "hooks": [{"type": "command", "command": "'/absolute/path/to/guard-python' -I -m storage_guard hook codex", "timeout": 300}]
    }]
  }
}
```

### Antigravity (`agy`)

Merge into `~/.gemini/config/hooks.json` (global) or `.agents/hooks.json` (workspace) and start a fresh session. `SessionStart` and `PreInvocation` inject status, warnings, and background recovery results as system messages. `PreToolUse` requests background cleanup in advisory mode and returns `{"decision": "deny", "reason": "..."}` if recovery fails in `"hook_mode": "enforce"`. Note that `PreInvocation` runs before each model call; the guard throttles checks to once every ten seconds.

```json
{
  "workspace-storage-guard": {
    "SessionStart": [
      {
        "type": "command",
        "command": "'/absolute/path/to/guard-python' -I -m storage_guard hook antigravity --event session-start",
        "timeout": 10
      }
    ],
    "PreInvocation": [
      {
        "type": "command",
        "command": "'/absolute/path/to/guard-python' -I -m storage_guard hook antigravity --event model",
        "timeout": 10
      }
    ],
    "PreToolUse": [
      {
        "matcher": "*",
        "hooks": [
          {
            "type": "command",
            "command": "'/absolute/path/to/guard-python' -I -m storage_guard hook antigravity",
            "timeout": 300
          }
        ]
      }
    ]
  }
}
```

## Schedule background checks on macOS

Install the CLI with uv, then download the sample LaunchAgent into `~/Library/LaunchAgents`. If the plist already exists, edit your copy.

```sh
guard_plist="$HOME/Library/LaunchAgents/io.github.workspace-storage-guard.plist"
mkdir -p "$HOME/Library/LaunchAgents"
if [ ! -e "$guard_plist" ]; then
	curl -fL \
		https://raw.githubusercontent.com/TonPC64/workspace-storage-guard/v0.5.16/examples/io.github.workspace-storage-guard.plist \
		-o "$guard_plist"
fi
```

Replace `ProgramArguments` in the plist with the following block. Substitute the value of `guard_python` from the CLI installation step.

```xml
<key>ProgramArguments</key>
<array>
	<string>/absolute/path/to/guard-python</string>
	<string>-I</string>
	<string>-m</string>
	<string>storage_guard</string>
	<string>background</string>
</array>
```

If the job uses a custom config, add `--config` and the absolute config path as two `<string>` items before `background`.

If cleanup needs `uv` or another tool outside the system `PATH`, add an `EnvironmentVariables` dictionary to the plist. Set its `PATH` to the directories that contain the tools followed by `/usr/bin:/bin:/usr/sbin:/sbin`. Run `dirname "$(command -v uv)"` to find the directory for `uv`.

Validate and load the LaunchAgent from your macOS login session. To reload an existing job after editing the plist, run `launchctl bootout "gui/$(id -u)/io.github.workspace-storage-guard"` before `bootstrap`.

```sh
plutil -lint "$guard_plist"
launchctl bootstrap "gui/$(id -u)" "$guard_plist"
launchctl print "gui/$(id -u)/io.github.workspace-storage-guard"
```

The job runs at sign-in and every five minutes while you are signed in. The `background` command skips a run when another guard holds the cleanup lock. On Linux, schedule `/absolute/path/to/guard-python -I -m storage_guard background` with your user scheduler.

## Uninstall

Remove the MCP server entry and guard hook from each client you configured. On macOS, unload the LaunchAgent before deleting its plist.

```sh
launchctl bootout "gui/$(id -u)/io.github.workspace-storage-guard"
```

If you installed the persistent CLI, remove it with `uv tool uninstall workspace-storage-guard`.

## Run from a checkout

To test source changes, install the MCP dependency in a virtual environment with Python 3.10 or newer. Run these commands from the repository root.

```sh
mcp_venv="$HOME/.local/share/workspace-storage-guard/mcp-venv"
python3 -m venv "$mcp_venv"
mcp_python="$mcp_venv/bin/python"
"$mcp_python" -m pip install -r requirements-mcp.txt
mcp_server="$PWD/mcp_server.py"
guard_config="${XDG_CONFIG_HOME:-$HOME/.config}/workspace-storage-guard/config.json"
```

Run the command for each client you use. In Hermes, enable all four tools when prompted.

```sh
hermes mcp add workspace-storage-guard --command "$mcp_python" --args "$mcp_server" --config "$guard_config"
claude mcp add --scope user --transport stdio workspace-storage-guard -- "$mcp_python" "$mcp_server" --config "$guard_config"
copilot mcp add --timeout 300000 workspace-storage-guard -- "$mcp_python" "$mcp_server" --config "$guard_config"
codex mcp add workspace-storage-guard -- "$mcp_python" "$mcp_server" --config "$guard_config"
```

Keep the checkout and virtual environment at the registered paths.

To use the checkout for terminal commands and hooks, substitute `"$mcp_python" -I "$PWD/storage_guard.py"` for `storage-guard` in terminal examples. For hook commands, use the absolute paths to that Python and `storage_guard.py` instead of the installed Python's `-I -m storage_guard`. Updating an MCP registration alone does not update an installed CLI or its hooks.

## Publish a release to PyPI

On the first upload, create an account-scoped [PyPI API token](https://pypi.org/manage/account/token/). From the repository checkout, run `gh secret set PYPI_API_TOKEN` and paste the token at the prompt. Once the project exists on PyPI, you can replace the secret with a project-scoped token.

If you keep the token in `~/.pypirc`, store it as `password` under `[pypi]` and restrict the file with `chmod 600 ~/.pypirc`. Run this from the repository to copy the token into the GitHub Actions secret without printing it.

```sh
python3 - <<'PY'
from configparser import ConfigParser
from pathlib import Path
import subprocess

config = ConfigParser(interpolation=None)
config.read(Path.home() / '.pypirc')
token = config.get('pypi', 'password', fallback='').strip()
if not token.startswith('pypi-'):
    raise SystemExit('Add your PyPI API token as password under [pypi] in ~/.pypirc')
subprocess.run(['gh', 'secret', 'set', 'PYPI_API_TOKEN'], input=token, text=True, check=True)
PY
```

For each new version, update `project.version` in `pyproject.toml`, push the commit and its matching `v<version>` tag, then publish the GitHub release for that tag. The [Publish to PyPI workflow](../.github/workflows/release.yml) builds the wheel and source distribution from the tag, checks the installed MCP command, and uploads both files to PyPI.

To publish an existing tag whose release predates the workflow, run it manually from `main`.

```sh
gh workflow run release.yml --ref main -f tag=v0.1.0
```

After the workflow succeeds, check the package from the public index.

```sh
uvx --default-index https://pypi.org/simple workspace-storage-guard@0.5.16 --help
```

[Astral guide to building and publishing a package](https://docs.astral.sh/uv/guides/package/#building-and-publishing-a-package)
