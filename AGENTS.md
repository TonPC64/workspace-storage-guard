# Workspace Storage Guard

- `storage_guard.py` owns scanning, cleanup, and the CLI used by agent hooks and the macOS LaunchAgent.
- `mcp_server.py` exposes `storage_status`, `scan_storage`, `scan_caches`, and `restore_storage` over stdio and delegates to the CLI. Checkout-based MCP registrations, hooks, and the LaunchAgent use absolute script paths. Update those callers if you move either entry point.
- Keep setup and usage instructions in `docs/`, generic config and LaunchAgent templates in `examples/`, and tests in `tests/`.

## Verify changes

From the repository root, run `python3 -m unittest -v`. Use the Python from the [MCP virtual environment](docs/setup.md#run-from-a-checkout) and have `lsof` and Cargo on `PATH` to exercise the full suite. Use `storage_status` to check the live MCP connection and temporary workspaces to test cleanup.

For packaging changes, run `uv build` and check the MCP handshake from the wheel with `uvx --from /path/to/wheel workspace-storage-guard`.

## Cleanup and privacy

- Preserve the cleanup allowlists, Git and filesystem eligibility checks, active-build checks, and cleanup lock. Forced cleanup bypasses free-space thresholds and still enforces eligibility. Invoke it on the live workspace only when the user explicitly requests forced cleanup.
- Keep installed config, local paths, private project names, and credentials out of commits. Use generic fixtures and examples in this public repository.
