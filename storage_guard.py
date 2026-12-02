#!/usr/bin/env python3
"""Scan workspace storage and reclaim allowlisted generated output when disk space is low."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


GIB = 1024 ** 3
RECOVERY_TIMEOUT = 240
DEFAULT_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / (
    "workspace-storage-guard/config.json"
)
MCP_SERVER = "workspace-storage-guard"
MCP_TOOLS = {
    "storage_status": "status",
    "scan_storage": "scan",
    "restore_storage": "guard",
}


class GuardError(Exception):
    pass


def relative_paths(data, key):
    entries = data.get(key, [])
    if not isinstance(entries, list) or any(not isinstance(entry, str) or not entry for entry in entries):
        raise GuardError(f"List {key} in a JSON array of paths.")
    paths = [Path(entry) for entry in entries]
    for path in paths:
        if path.is_absolute() or any(part.casefold() in ("..", ".git") for part in path.parts):
            raise GuardError(f"Use workspace-relative paths outside Git metadata in {key}.")
    return paths


def read_config(path):
    data = json.loads(path.read_text())
    workspace = Path(data["workspace"]).expanduser().resolve(strict=True)
    minimum = data["min_free_gib"]
    target = data["target_free_gib"]
    projects = relative_paths(data, "cargo_projects")
    generated = relative_paths(data, "disposable_paths")
    if not workspace.is_dir() or type(minimum) is not int or type(target) is not int:
        raise GuardError("Use a workspace directory and integer GiB thresholds.")
    if not 0 < minimum <= target:
        raise GuardError("Set thresholds such that 0 < min_free_gib <= target_free_gib.")
    for directory in generated:
        if not directory.parts:
            raise GuardError("disposable_paths cannot include the workspace root.")
        parts = tuple(part.casefold() for part in directory.parts)
        for project in projects:
            cargo_target = tuple(part.casefold() for part in (project / "target").parts)
            common = min(len(parts), len(cargo_target))
            if parts[:common] == cargo_target[:common]:
                raise GuardError(f"disposable_paths overlaps a Cargo target: {directory}")
    cargo = Path(data["cargo"]).expanduser() if "cargo" in data else None
    if cargo is not None and not cargo.is_absolute():
        raise GuardError("Set cargo to an absolute executable path.")
    return workspace, minimum * GIB, target * GIB, projects, cargo, generated


def free_bytes(workspace):
    volume = os.statvfs(workspace)
    return volume.f_bavail * volume.f_frsize


def cargo_busy():
    result = subprocess.run(
        ["pgrep", "-x", "cargo|rustc|rustdoc"], stdout=subprocess.DEVNULL, timeout=5
    )
    if result.returncode not in (0, 1):
        raise GuardError("Could not check for running Cargo or Rust compiler processes.")
    return result.returncode == 0


def disposable_worktree(directory, filesystem):
    if not directory.is_dir() or directory.resolve() != directory or directory.stat().st_dev != filesystem:
        return None
    git = ["git", "--no-optional-locks"]
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    ignored = subprocess.run(
        [*git, "check-ignore", "-q", "--", f"./{directory.name}/"],
        cwd=directory.parent, env=env, stderr=subprocess.DEVNULL, timeout=5,
    )
    if ignored.returncode != 0:
        return None
    tracked = subprocess.check_output(
        [*git, "ls-files", "-z", "--", f":(icase,literal){directory.name}"],
        cwd=directory.parent, env=env, timeout=5,
    )
    if tracked:
        return None
    root = subprocess.check_output(
        [*git, "rev-parse", "--show-toplevel"], cwd=directory.parent, env=env, timeout=5,
    )
    return Path(os.fsdecode(root.removesuffix(b"\n"))).resolve()


def eligible(project, filesystem):
    if disposable_worktree(project / "target/debug", filesystem) is None:
        return False
    manifest = project / "Cargo.toml"
    tag = project / "target/CACHEDIR.TAG"
    if not manifest.is_file() or manifest.is_symlink() or not tag.is_file() or tag.is_symlink():
        return False
    with tag.open("rb") as file:
        return file.readline(64).rstrip() == b"Signature: 8a477f597d28d172789f06886806bc55"


def scan(workspace):
    output = subprocess.check_output(["du", "-kx", "-d", "2", str(workspace)], text=True)
    sizes = []
    for line in output.splitlines():
        blocks, separator, path = line.partition("\t")
        if separator and blocks.isdecimal():
            sizes.append((int(blocks), path))
    return "\n".join(f"{blocks / 1024 ** 2:8.2f} GiB  {path}"
                     for blocks, path in sorted(sizes, reverse=True)[:20])


def clean_generated(directory, filesystem, deadline):
    root = disposable_worktree(directory, filesystem)
    if root is None:
        return
    cwd_fields = subprocess.check_output(
        ["lsof", "-a", "-u", str(os.getuid()), "-d", "cwd", "-F0n"], timeout=5,
    ).split(b"\0")
    for field in cwd_fields:
        field = field.lstrip(b"\n")
        if field.startswith(b"n/") and Path(os.fsdecode(field[1:])).is_relative_to(root):
            raise GuardError("A process is working in this Git checkout.")
    find = ["find", "-P", str(directory), "-xdev"]
    keep = subprocess.check_output(
        [*find, "(", "-iname", ".git", "-o", "-mmin", "-1440", ")", "-print", "-quit"],
        timeout=max(0, deadline - time.monotonic()),
    )
    if keep:
        raise GuardError("Contains Git metadata or files modified in the past 24 hours.")
    # shortcut: an independent process can reopen this cache after the check, coordinate if needed.
    subprocess.run([*find, "-depth", "-delete"], check=True, capture_output=True, text=True,
                   timeout=max(0, deadline - time.monotonic()))


def recover(path, workspace, minimum, target, projects, cargo, background, generated=(), *, force=False):
    if background and free_bytes(workspace) >= minimum:
        return ""

    deadline = time.monotonic() + RECOVERY_TIMEOUT
    lock = path.with_name("cleanup.lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as file:
        while True:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if background:
                    return ""
                if time.monotonic() >= deadline:
                    raise GuardError("Another storage cleanup is still running. Retry shortly.")
                time.sleep(0.25)

        before = free_bytes(workspace)
        if not force and before >= minimum:
            return ""
        failures = []
        filesystem = workspace.stat().st_dev
        for relative in projects:
            project = workspace / relative
            if not force and free_bytes(workspace) >= target:
                break
            if time.monotonic() >= deadline:
                failures.append("Cleanup reached its time limit. Retry to continue.")
                break
            try:
                if not eligible(project, filesystem):
                    continue
                executable = str(cargo) if cargo else shutil.which("cargo")
                if executable is None or not os.access(executable, os.X_OK):
                    failures.append("Cargo is unavailable. Set its executable path in the guard config.")
                    break
                cargo_env = dict(os.environ, PATH=os.pathsep.join([
                    str(Path(executable).parent), *os.get_exec_path()
                ]))
                # shortcut: external builds can start after pgrep, coordinate builds if this becomes frequent.
                if cargo_busy():
                    failures.append("A Cargo or Rust compiler process is running. Retry when it finishes.")
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    failures.append("Cleanup reached its time limit. Retry to continue.")
                    break
                subprocess.run(
                    [executable, "clean", "--frozen", "--profile", "dev",
                     "--target-dir", str(project / "target"), "--config",
                     f"build.build-dir={json.dumps(str(project / 'target'), ensure_ascii=False)}"],
                    cwd=project, env=cargo_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    check=True, text=True, timeout=remaining,
                )
            except subprocess.CalledProcessError as error:
                details = (error.stderr or str(error)).strip()[-400:]
                failures.append(f"{relative}: {details}")
            except (OSError, subprocess.SubprocessError) as error:
                failures.append(f"{relative}: {error}")

        for relative in generated:
            if not force and free_bytes(workspace) >= target:
                break
            if time.monotonic() >= deadline:
                failures.append("Cleanup reached its time limit. Retry to continue.")
                break
            try:
                clean_generated(workspace / relative, filesystem, deadline)
            except subprocess.CalledProcessError as error:
                details = (error.stderr or str(error)).strip()[-400:]
                failures.append(f"{relative}: {details}")
            except (GuardError, OSError, subprocess.SubprocessError) as error:
                failures.append(f"{relative}: {error}")

        after = free_bytes(workspace)
        if after < minimum:
            details = " ".join(failures) or "Run storage_guard.py scan to review workspace usage."
            raise GuardError(
                f"{after / GIB:.1f} GiB free, below the {minimum // GIB} GiB minimum. {details}"
            )
        summary = f"Free space was {before / GIB:.1f} GiB before cleanup and {after / GIB:.1f} GiB afterward."
        return " ".join([summary, *failures])


def reply(mode, client, error, message):
    if mode == "hook":
        if error and client == "copilot":
            print(json.dumps({"permissionDecision": "deny", "permissionDecisionReason": message}))
            return 0
        if error:
            print(message, file=sys.stderr)
            return 2
        return 0
    if message:
        print(message, file=sys.stderr if error else sys.stdout)
    return 2 if error else 0


def storage_tool_call(client):
    if sys.stdin.isatty():
        return False
    try:
        event = json.load(sys.stdin)
    except (ValueError, OSError, RecursionError):
        return False
    key = "toolName" if client == "copilot" else "tool_name"
    name = event.get(key) if isinstance(event, dict) else None
    if not isinstance(name, str):
        return False
    if client == "copilot":
        server, _, tool = name.rpartition("-")
        return server == MCP_SERVER and tool in MCP_TOOLS
    server, _, tool = name.rpartition("__")
    return tool in MCP_TOOLS and server in (f"mcp__{MCP_SERVER}", f"mcp__{MCP_SERVER.replace('-', '_')}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="mode", required=True)
    for mode in ("status", "scan", "background"):
        commands.add_parser(mode)
    manual = commands.add_parser("guard")
    manual.add_argument("--force", action="store_true", help="clean all eligible paths regardless of free space")
    hook = commands.add_parser("hook")
    hook.add_argument("client", choices=("claude", "codex", "copilot", "hermes"))
    args = parser.parse_args()
    client = getattr(args, "client", None)
    if args.mode == "hook" and storage_tool_call(client):
        return 0
    try:
        workspace, minimum, target, projects, cargo, generated = read_config(args.config)
        if args.mode == "status":
            message = (
                f"{free_bytes(workspace) / GIB:.1f} GiB free. "
                f"Cleanup starts below {minimum // GIB} GiB and aims for {target // GIB} GiB."
            )
        elif args.mode == "scan":
            message = f"{free_bytes(workspace) / GIB:.1f} GiB free on the workspace volume.\n{scan(workspace)}"
        else:
            message = recover(
                args.config, workspace, minimum, target, projects, cargo, args.mode == "background", generated,
                force=getattr(args, "force", False),
            )
    except (GuardError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as err:
        return reply(args.mode, client, True, f"Workspace storage guard: {err}")
    return reply(args.mode, client, False, message)


if __name__ == "__main__":
    sys.exit(main())
