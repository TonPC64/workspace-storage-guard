# Workspace Storage Guard

Check free space on the volume that holds your workspace. Find large directories and reclaim generated files from projects you put on an allowlist.

Run the guard from your terminal or connect its local MCP server to Hermes Agent, Claude Code, GitHub Copilot CLI, and Codex. Use agent hooks and a macOS LaunchAgent to check storage automatically.

- Create your config, register MCP clients, and schedule background checks. [Set up Workspace Storage Guard](docs/setup.md)
- Check space, diagnose large directories, and force cleanup from an agent or terminal. [Use Workspace Storage Guard](docs/usage.md)

## Repository layout

- [`storage_guard.py`](storage_guard.py) is the command-line entry point for the guard, hooks, and scheduler.
- [`mcp_server.py`](mcp_server.py) is the local MCP entry point.
- [`docs/`](docs/) contains the setup and usage guides.
- [`examples/`](examples/) contains the sample config and macOS LaunchAgent.
- [`tests/`](tests/) contains the CLI and MCP tests.

Run the tests from the repository root. Use the MCP virtual environment's Python to include the MCP test.

```sh
python3 -m unittest -v
```
