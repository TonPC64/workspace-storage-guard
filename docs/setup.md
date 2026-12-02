# Set up Workspace Storage Guard

The CLI runs on macOS or Linux with Python 3.9+ and Git. For `disposable_paths` cleanup, install `lsof` and `find`. Cargo cleanup requires `pgrep` and a Cargo version that supports `cargo clean --profile dev` and `build.build-dir`. MCP requires Python 3.10+.

## Create a local config

Clone the repository to a directory where you can keep it. Run the setup commands from that checkout.

```sh
guard_config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/workspace-storage-guard"
guard_config="$guard_config_dir/config.json"
mkdir -p "$guard_config_dir"
if [ ! -e "$guard_config" ]; then
	cp examples/config.json "$guard_config"
fi
```

Edit the local `config.json`. Set `workspace` to the directory to scan. Set `min_free_gib` and `target_free_gib` to positive integers, with the target equal to or higher than the minimum. The minimum starts cleanup, and the target tells the guard when to stop trying new candidates.

Add exact paths relative to `workspace` to either cleanup allowlist. Each allowlist is optional.

- `cargo_projects` lists Cargo project directories whose `target/debug` trees you can rebuild. Set `cargo` to an absolute executable path if the scheduler or clients need a custom Cargo binary.
- `disposable_paths` lists directories you can recreate in full, such as Next.js `.next`, Swift `.build`, or `node_modules` in a project with a lockfile.

Verify that the guard reads your config and reports the volume's free space.

```sh
python3 storage_guard.py --config "$guard_config" status
```

### Enable optional checks and cleanup

| Setting | Default | Behavior |
| --- | --- | --- |
| `hook_mode` | `"advisory"` | Schedules background cleanup when space is low and lets the tool call proceed. Use `"enforce"` to make pre-tool hooks wait for recovery and block the call if recovery fails. Config errors let the call proceed in either mode. |
| `cache_cleanup` | `[]` | Lists global developer caches to clean after workspace cleanup, in the order given. |
| `containers.enabled` | `false` | Adds local container storage to status and allows cleanup of dangling images under disk pressure. Docker-compatible engines also prune unused build cache. |
| `containers.runtime` | `"docker"` | Uses the active local Docker context. Set to `"podman"` to use the native Podman CLI. |
| `containers.prune_stopped` | `false` | Also prunes stopped containers created more than 24 hours ago. This deletes their writable layers. |
| `max_mem_used_pct` | `null` | Set an integer from 1 to 100 to warn when memory use exceeds that percentage. The guard reports the five largest processes by resident memory. |
| `notify` | `false` | Sends a desktop notification when a background check finishes below the disk minimum or above the memory threshold. Requires a graphical user session and `notify-send` on Linux. |
| `notify_cooldown_min` | `30` | Minimum time between desktop notifications. |

The guard resolves optional command-line tools from its own `PATH`. If you use a scheduler, include the directories where you installed those tools in the scheduler's environment. [Cleanup scope and container support](usage.md#optional-cleanup-outside-the-workspace)

## Register the local MCP server

### Run with uvx

Install `uv` and create the local config above. For a new registration, run the command for each client you use. In Hermes, enable all three tools when prompted. [Install uv](https://docs.astral.sh/uv/getting-started/installation/)

```sh
uvx_bin="$(command -v uvx)"
guard_package='workspace-storage-guard@0.4.1'
guard_config="${XDG_CONFIG_HOME:-$HOME/.config}/workspace-storage-guard/config.json"

hermes mcp add workspace-storage-guard --command "$uvx_bin" --args "$guard_package" --config "$guard_config"
claude mcp add --scope user --transport stdio workspace-storage-guard -- "$uvx_bin" "$guard_package" --config "$guard_config"
copilot mcp add --timeout 300000 workspace-storage-guard -- "$uvx_bin" "$guard_package" --config "$guard_config"
codex mcp add workspace-storage-guard -- "$uvx_bin" "$guard_package" --config "$guard_config"
```

The first launch needs access to public PyPI to install the server and its dependencies. Hooks and the LaunchAgent use `storage_guard.py` from a checkout.

### Switch an existing registration to uvx

Run `command -v uvx` to get the executable's absolute path. Find the existing `workspace-storage-guard` entry in your client's user config. These are the default locations on macOS.

| Client | User config | Entry |
| --- | --- | --- |
| Hermes Agent | `~/.hermes/config.yaml` | `mcp_servers.workspace-storage-guard` |
| Claude Code | `~/.claude.json` | `mcpServers.workspace-storage-guard` |
| GitHub Copilot CLI | `~/.copilot/mcp-config.json` | `mcpServers.workspace-storage-guard` |
| Codex | `~/.codex/config.toml` | `[mcp_servers.workspace-storage-guard]` |

Set `command` to the absolute `uvx` path. In `args`, replace the path to `mcp_server.py` or the Git-based package arguments with `workspace-storage-guard@0.4.1`. Keep your existing `--config` path, tool selection, and timeouts. You can omit `--config` when using the default config location.

```json
[
  "workspace-storage-guard@0.4.1",
  "--config",
  "/path/to/config.json"
]
```

Start a fresh session to load the updated entry. [Check the MCP connection](usage.md#check-the-mcp-connection)

### Run from a checkout

Install the MCP dependency in a virtual environment. Run these commands from the repository root.

```sh
mcp_venv="$HOME/.local/share/workspace-storage-guard/mcp-venv"
python3 -m venv "$mcp_venv"
mcp_python="$mcp_venv/bin/python"
"$mcp_python" -m pip install -r requirements-mcp.txt
mcp_server="$PWD/mcp_server.py"
guard_config="${XDG_CONFIG_HOME:-$HOME/.config}/workspace-storage-guard/config.json"
```

Run the command for each client you use. In Hermes, enable all three tools when prompted.

```sh
hermes mcp add workspace-storage-guard --command "$mcp_python" --args "$mcp_server" --config "$guard_config"
claude mcp add --scope user --transport stdio workspace-storage-guard -- "$mcp_python" "$mcp_server" --config "$guard_config"
copilot mcp add --timeout 300000 workspace-storage-guard -- "$mcp_python" "$mcp_server" --config "$guard_config"
codex mcp add workspace-storage-guard -- "$mcp_python" "$mcp_server" --config "$guard_config"
```

Keep the checkout and virtual environment at the registered paths.

### Verify the connection

For Codex, add `tool_timeout_sec = 300` under the generated `[mcp_servers.workspace-storage-guard]` section in your Codex config.

Start a fresh agent session and ask the agent to call `storage_status` on `workspace-storage-guard`. Look for the free-space reading and thresholds from the CLI status check. Each client launches its MCP server over stdio.

## Connect agent hooks

Replace `/absolute/path/to/python3` and `/absolute/path/to/storage_guard.py` with your actual paths. Quote each path in the command if it contains spaces. Add `--config /absolute/path/to/config.json` before `hook` if the agent runs with a different config home. Merge the entries into existing settings and retain any current hooks.

Advisory hooks check free space at most every ten seconds per event. When space is low, a hook requests detached cleanup and returns immediately. The session-start hooks report disk and optional memory status when a session starts. Enforcement applies to pre-tool hooks and can wait up to four minutes for cleanup.

### Hermes Agent

Add the following to `~/.hermes/config.yaml`. Approve both commands when Hermes prompts you. The `pre_llm_call` hook adds warnings to the model context. Run `hermes hooks test pre_tool_call --for-tool terminal` and `hermes hooks test pre_llm_call` to exercise the hooks.

```yaml
hooks:
  pre_tool_call:
    - command: '/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook hermes'
      timeout: 300
  pre_llm_call:
    - command: '/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook hermes --event model'
```

Leave Hermes's default fail-open hook behavior for advisory use. To make Hermes enforce recovery, use both `"hook_mode": "enforce"` in Storage Guard and `fail_closed: true` for the `pre_tool_call` entry.

### Claude Code

Merge into `~/.claude/settings.json` and start a fresh session. [Claude Code hooks](https://code.claude.com/docs/en/hooks)

```json
{
  "hooks": {
    "SessionStart": [{
      "hooks": [{"type": "command", "command": "/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook claude --event session-start", "timeout": 10}]
    }],
    "PreToolUse": [{
      "hooks": [{"type": "command", "command": "/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook claude", "timeout": 300}]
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
    "sessionStart": [{"type": "command", "bash": "/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook copilot --event session-start", "timeoutSec": 10}],
    "preToolUse": [{"type": "command", "bash": "/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook copilot", "timeoutSec": 300}],
    "postToolUse": [{"type": "command", "bash": "/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook copilot --event post-tool", "timeoutSec": 10}]
  }
}
```

### Codex

Merge into `~/.codex/hooks.json`. In a new Codex session, open `/hooks`, review the command, and trust it. Codex dispatches `PreToolUse` for supported calls such as shell execution and `apply_patch`. [Codex hooks](https://learn.chatgpt.com/docs/hooks)

```json
{
  "hooks": {
    "SessionStart": [{
      "hooks": [{"type": "command", "command": "/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook codex --event session-start", "timeout": 10}]
    }],
    "PreToolUse": [{
      "hooks": [{"type": "command", "command": "/absolute/path/to/python3 /absolute/path/to/storage_guard.py hook codex", "timeout": 300}]
    }]
  }
}
```

## Schedule background checks on macOS

Copy the example [LaunchAgent plist](../examples/io.github.workspace-storage-guard.plist) into `~/Library/LaunchAgents`. If you already installed the LaunchAgent, edit your installed copy.

```sh
guard_plist="$HOME/Library/LaunchAgents/io.github.workspace-storage-guard.plist"
mkdir -p "$HOME/Library/LaunchAgents"
if [ ! -e "$guard_plist" ]; then
	cp examples/io.github.workspace-storage-guard.plist "$guard_plist"
fi
```

Edit the installed plist and replace the Python and script paths with absolute paths. If your config lives outside the default location, add `--config` and the absolute config path as two items before `background` in `ProgramArguments`.

Validate and load the LaunchAgent from your macOS login session. To reload an existing job after editing the plist, run `launchctl bootout "gui/$(id -u)/io.github.workspace-storage-guard"` before `bootstrap`.

```sh
plutil -lint "$guard_plist"
launchctl bootstrap "gui/$(id -u)" "$guard_plist"
launchctl print "gui/$(id -u)/io.github.workspace-storage-guard"
```

The sample runs at sign-in and every five minutes while you are signed in. The `background` command skips a run when another guard holds the cleanup lock. On Linux, schedule `python3 /absolute/path/to/storage_guard.py background` with your user scheduler.

## Uninstall

Remove the MCP server entry and guard hook from each client you configured. On macOS, unload the LaunchAgent before deleting its plist.

```sh
launchctl bootout "gui/$(id -u)/io.github.workspace-storage-guard"
```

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
uvx workspace-storage-guard@0.4.1 --help
```

[Astral guide to building and publishing a package](https://docs.astral.sh/uv/guides/package/#building-and-publishing-a-package)
