# Workspace Storage Guard

Workspace Storage Guard is a local MCP server and command-line tool for software developers on macOS and Linux. It reports free space, ranks workspace directories by size, and reclaims allowlisted build output such as Cargo debug artifacts, Next.js caches, and `node_modules`. Optional cleanup covers developer caches and unused container resources on Rancher Desktop, Colima, Docker Desktop, Podman, and Kiri.

## Install from PyPI

Install uv and create your local config. Then run the published MCP server with `uvx` in Hermes Agent, Claude Code, GitHub Copilot CLI, or Codex. [Setup guide](docs/setup.md)

For example, register it in Codex using the package from PyPI.

```sh
codex mcp add workspace-storage-guard -- "$(command -v uvx)" \
	--default-index https://pypi.org/simple workspace-storage-guard@0.4.1
```

Start a fresh agent session and ask it to call `storage_status`.

For terminal commands, hooks, or the macOS LaunchAgent, install a persistent copy with `uv tool install`. [Install the CLI](docs/setup.md#install-the-cli-with-uv)

## Check and reclaim space

- `storage_status` reports free space and cleanup thresholds, with optional memory and container usage.
- `scan_storage` ranks the largest directories in your workspace.
- `restore_storage` starts configured cleanup when free space drops below your minimum. Pass `{"force": true}` to clean every eligible workspace output regardless of free space.

Your workspace path and allowlists live in a per-user local config. Scan results include local paths and may be shared with your agent’s model provider. [Usage guide](docs/usage.md)

## Automate checks

Run Storage Guard from the terminal, add advisory hooks to your agents, or schedule checks with a macOS LaunchAgent. The example LaunchAgent runs at sign-in and every five minutes. Enable desktop notifications for low disk space or high memory use. [Hook and LaunchAgent setup](docs/setup.md#connect-agent-hooks)

[Publish a release to PyPI](docs/setup.md#publish-a-release-to-pypi)
