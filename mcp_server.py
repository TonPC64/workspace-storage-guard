#!/usr/bin/env python3
"""Serve Workspace Storage Guard tools over local MCP stdio."""

import argparse
import asyncio
from contextlib import suppress
import os
from pathlib import Path
import signal
import subprocess
import sys

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp_types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations

from storage_guard import DEFAULT_CONFIG, MCP_SERVER, MCP_TOOLS


GUARD = Path(__file__).resolve().with_name("storage_guard.py")
TOOL_DESCRIPTIONS = {
    "storage_status": "Report workspace free space and thresholds, plus memory and container usage when enabled.",
    "scan_storage": "Report the largest workspace directories, including local paths. "
                    "Set depth to the maximum directory level to report (default 2).",
    "scan_caches": "Report developer cache disk usage, including local paths, without cleaning caches.",
    "restore_storage": "Clean allowlisted workspace output, then any enabled developer caches and container "
                       "resources while space is low. Set dry_run to true to preview eligible actions and skip "
                       "reasons without deleting files. Set force to true only when the user explicitly requests "
                       "workspace cleanup regardless of free space.",
}


def run_guard(config, mode, force, dry_run=False, depth=None):
    command = [sys.executable, str(GUARD), "--config", str(config), mode]
    if force:
        command.append("--force")
    if dry_run:
        command.append("--dry-run")
    if depth is not None:
        command.extend(("--depth", str(depth)))
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace", start_new_session=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=285)
        except subprocess.TimeoutExpired:
            # Stop child commands such as du as well as the guard.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise
    if process.returncode:
        return stderr.strip() or f"Storage guard exited with status {process.returncode}.", True
    return stdout.strip() or "Free space meets the minimum. Cleanup skipped.", False


async def serve(config):
    async def list_tools(_context, _params):
        return ListToolsResult(tools=[
            Tool(
                name=name, description=TOOL_DESCRIPTIONS[name],
                input_schema={
                    "type": "object", "additionalProperties": False,
                    "properties": {
                        "force": {"type": "boolean", "default": False},
                        "dry_run": {"type": "boolean", "default": False},
                    } if mode == "guard" else {
                        "depth": {"type": "integer", "minimum": 0, "default": 2},
                    } if mode == "scan" else {},
                },
                annotations=ToolAnnotations(read_only_hint=mode != "guard", destructive_hint=mode == "guard",
                                            open_world_hint=False),
            ) for name, mode in MCP_TOOLS.items()
        ])

    async def call_tool(_context, params):
        args = params.arguments or {}
        force = args.get("force", False)
        dry_run = args.get("dry_run", False)
        depth = args.get("depth")
        if params.name not in MCP_TOOLS:
            message, error = "Unknown storage tool.", True
        elif params.name == "restore_storage" and (
            not set(args) <= {"force", "dry_run"} or type(force) is not bool or type(dry_run) is not bool
        ):
            message, error = "restore_storage accepts only boolean force and dry_run arguments.", True
        elif params.name == "scan_storage" and (
            not set(args) <= {"depth"} or ("depth" in args and (type(depth) is not int or depth < 0))
        ):
            message, error = "scan_storage accepts only a non-negative integer depth.", True
        elif params.name in ("storage_status", "scan_caches") and args:
            message, error = f"{params.name} does not accept arguments.", True
        else:
            try:
                message, error = await asyncio.to_thread(
                    run_guard, config, MCP_TOOLS[params.name], force, dry_run, depth
                )
            except subprocess.TimeoutExpired:
                message, error = "Storage operation timed out. Check free space before retrying.", True
            except OSError as exc:
                message, error = f"Workspace storage guard: {exc}", True
        return CallToolResult(content=[TextContent(type="text", text=message)], is_error=error)

    server = Server(MCP_SERVER, on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    config = parser.parse_args().config.expanduser().absolute()
    os.chdir("/")  # Starting in a Git checkout would make the guard treat it as in use.
    asyncio.run(serve(config))


if __name__ == "__main__":
    main()
