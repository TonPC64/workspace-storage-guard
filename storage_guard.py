#!/usr/bin/env python3
"""Reclaim allowlisted Cargo development artifacts when disk space is low."""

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


class GuardError(Exception):
    pass


def read_config(path):
    data = json.loads(path.read_text())
    workspace = Path(data["workspace"]).expanduser().resolve(strict=True)
    minimum = data["min_free_gib"]
    target = data["target_free_gib"]
    entries = data["cargo_projects"]
    if not isinstance(entries, list) or any(not isinstance(entry, str) or not entry for entry in entries):
        raise GuardError("List Cargo projects in a JSON array of paths.")
    projects = [Path(entry) for entry in entries]
    if not workspace.is_dir() or type(minimum) is not int or type(target) is not int:
        raise GuardError("Use a workspace directory and integer GiB thresholds.")
    if not 0 < minimum <= target:
        raise GuardError("Set thresholds such that 0 < min_free_gib <= target_free_gib.")
    if any(project.is_absolute() or ".." in project.parts for project in projects):
        raise GuardError("List Cargo projects by workspace-relative path.")
    cargo = Path(data["cargo"]).expanduser() if "cargo" in data else None
    if cargo is not None and not cargo.is_absolute():
        raise GuardError("Set cargo to an absolute executable path.")
    return workspace, minimum * GIB, target * GIB, projects, cargo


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


def eligible(project, filesystem):
    debug = project / "target/debug"
    if not debug.is_dir() or debug.resolve() != debug or debug.stat().st_dev != filesystem:
        return False
    tag = project / "target/CACHEDIR.TAG"
    if not tag.is_file() or tag.is_symlink():
        return False
    with tag.open("rb") as file:
        if file.readline(64).rstrip() != b"Signature: 8a477f597d28d172789f06886806bc55":
            return False
    manifest = project / "Cargo.toml"
    if not manifest.is_file() or manifest.is_symlink():
        return False
    git = ["git", "--no-optional-locks"]
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    ignored = subprocess.run(
        [*git, "check-ignore", "-q", "--", "target/debug/"],
        cwd=project, env=env, stderr=subprocess.DEVNULL, timeout=5,
    )
    if ignored.returncode != 0:
        return False
    tracked = subprocess.check_output(
        [*git, "ls-files", "-z", "--", ":(icase,literal)target/debug"],
        cwd=project, env=env, timeout=5,
    )
    return not tracked


def recover(path, workspace, minimum, target, projects, cargo, background):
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
        if before >= minimum:
            return ""
        executable = str(cargo) if cargo else shutil.which("cargo")
        if executable is None or not os.access(executable, os.X_OK):
            raise GuardError("Cargo is unavailable. Set its executable path in the guard config.")
        cargo_path = [str(Path(executable).parent), *os.get_exec_path()]
        cargo_env = dict(os.environ, PATH=os.pathsep.join(cargo_path))

        failures = []
        filesystem = workspace.stat().st_dev
        for relative in projects:
            project = workspace / relative
            if free_bytes(workspace) >= target:
                break
            if time.monotonic() >= deadline:
                failures.append("Cleanup reached its time limit. Retry to continue.")
                break
            try:
                if not eligible(project, filesystem):
                    continue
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

        after = free_bytes(workspace)
        if after < minimum:
            details = " ".join(failures) or "Review other disk usage or expand the Cargo allowlist."
            raise GuardError(
                f"{after / GIB:.1f} GiB free, below the {minimum // GIB} GiB minimum. {details}"
            )
        summary = f"Free space rose from {before / GIB:.1f} GiB to {after / GIB:.1f} GiB."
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = parser.add_subparsers(dest="mode", required=True)
    for mode in ("status", "guard", "background"):
        commands.add_parser(mode)
    hook = commands.add_parser("hook")
    hook.add_argument("client", choices=("claude", "codex", "copilot", "hermes"))
    args = parser.parse_args()
    client = getattr(args, "client", None)
    try:
        workspace, minimum, target, projects, cargo = read_config(args.config)
        if args.mode == "status":
            message = (
                f"{free_bytes(workspace) / GIB:.1f} GiB free. "
                f"Cleanup starts below {minimum // GIB} GiB and aims for {target // GIB} GiB."
            )
        else:
            message = recover(
                args.config, workspace, minimum, target, projects, cargo, args.mode == "background"
            )
    except (GuardError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as err:
        return reply(args.mode, client, True, f"Workspace storage guard: {err}")
    return reply(args.mode, client, False, message)


if __name__ == "__main__":
    sys.exit(main())
