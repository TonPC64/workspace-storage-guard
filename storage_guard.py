#!/usr/bin/env python3
"""Scan workspace storage and reclaim allowlisted generated output when disk space is low."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid


GIB = 1024 ** 3
MIB = 1024 ** 2
KIB = 1024
RECOVERY_TIMEOUT = 240
HOOK_CHECK_INTERVAL = 10
CACHE_COMMANDS = {
    "go-build": ("go", "clean", "-cache"),
    "go-modules": ("go", "clean", "-modcache"),
    "npm": ("npm", "cache", "clean", "--force"),
    "pnpm-store": ("pnpm", "store", "prune"),
    "pip": ("pip3", "cache", "purge"),
    "uv": ("uv", "cache", "clean"),
    "homebrew": ("brew", "cleanup", "-s", "--prune=7"),
    "xcode-unavailable-simulators": ("xcrun", "simctl", "delete", "unavailable"),
}
ACTIVE_WORK = {
    "go-build": r"(?:\S*/)?go\s+(?:build|test|run|install|vet|generate)(?:\s|$)",
    "go-modules": r"(?:\S*/)?go\s+(?:build|test|run|install|vet|generate|mod|get)(?:\s|$)",
    "uv": (r"(?:\S*/)?uv\s+(?:pip|sync|lock|add|remove|build|export|tree|"
           r"cache\s+clean|python\s+install|tool\s+install|tool\s+upgrade)(?:\s|$)"),
    "npm": r"(?:(?:\S*/)?node\s+)?(?:\S*/)?npm(?:-cli\.js)?\s+(?:install|i|ci|add|update)(?:\s|$)",
    "pnpm-store": r"(?:(?:\S*/)?node\s+)?(?:\S*/)?pnpm(?:\.cjs)?\s+(?:install|i|ci|add|update)(?:\s|$)",
    "playwright": r"(?:\S*/)?playwright(?:\s|$)",
    "golangci-lint": r"(?:\S*/)?golangci-lint(?:\s|$)",
    "codex-desktop": r"(?:^|/)(?:ChatGPT|Codex)\.app/|(?:^|/)(?:[Cc]odex|codex-[^/ ]+)(?:\s|$)",
    "claude-desktop": r"(?:^|/)[Cc]laude\.app/|(?:^|/)[Cc]laude(?:\s|$)",
    "docker": (r"(?:(?:\S*/)?docker\s+(?:build|buildx|compose)(?:\s|$)|"
               r"(?:\S*/)?docker-compose(?:\s|$)|"
               r"(?:(?:\S*/)?python(?:3(?:\.\d+)?)?\s+)?(?:\S*/)?pre-commit(?:\s|$))"),
    "podman": r"(?:\S*/)?podman\s+(?:build|compose)(?:\s|$)",
}
CACHE_PATH_COMMANDS = {
    "go-build": ("env", "GOCACHE"),
    "go-modules": ("env", "GOMODCACHE"),
    "npm": ("config", "get", "cache"),
    "pnpm-store": ("store", "path"),
}
CACHE_SCAN_COMMANDS = {
    "go-build": ("go", *CACHE_PATH_COMMANDS["go-build"]),
    "go-modules": ("go", *CACHE_PATH_COMMANDS["go-modules"]),
    "npm": ("npm", *CACHE_PATH_COMMANDS["npm"]),
    "pnpm-store": ("pnpm", *CACHE_PATH_COMMANDS["pnpm-store"]),
    "pip": ("pip3", "cache", "dir"),
    "uv": ("uv", "cache", "dir"),
    "homebrew": ("brew", "--cache"),
}
DIRECTORY_CACHES = {
    "playwright": ("ms-playwright", "ms-playwright-mcp"),
    "golangci-lint": ("golangci-lint",),
    "goimports": ("goimports",),
}
AI_DESKTOP_CACHES = ("codex-desktop", "claude-desktop")
SPECIAL_CACHES = (
    "xcode-derived-data",
    "xcode-simulator-caches",
    "xcode-unused-runtimes",
    *DIRECTORY_CACHES,
    *AI_DESKTOP_CACHES,
)
TEST_IMAGE_PATTERN = re.compile(r"^pre-commit-integration-.*-test:")
DEFAULT_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / (
    "workspace-storage-guard/config.json"
)
MCP_SERVER = "workspace-storage-guard"
MCP_TOOLS = {
    "storage_status": "status",
    "scan_storage": "scan",
    "scan_caches": "scan-caches",
    "restore_storage": "guard",
}
# shortcut: default disk locations only, consult vendor settings if relocated disks need reporting.
DESKTOP_DISKS = {
    "Docker Desktop": "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw",
    "OrbStack": "Library/Group Containers/HUAQ24HBR6.dev.orbstack/data/data.img",
}


class GuardError(Exception):
    pass


class ReadOnlyContainerStore(Exception):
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
    if data.get("hook_mode", "advisory") not in ("advisory", "enforce"):
        raise GuardError("Set hook_mode to advisory or enforce.")
    memory_limit = data.get("max_mem_used_pct")
    if memory_limit is not None and (type(memory_limit) is not int or not 1 <= memory_limit <= 100):
        raise GuardError("Set max_mem_used_pct to an integer from 1 to 100.")
    cooldown = data.get("notify_cooldown_min", 30)
    if type(data.get("notify", False)) is not bool or type(cooldown) is not int or cooldown < 1:
        raise GuardError("Set notify to a boolean and notify_cooldown_min to a positive integer.")
    caches = data.get("cache_cleanup", [])
    if not isinstance(caches, list) or any(
        not isinstance(name, str) or name not in (*CACHE_COMMANDS, *SPECIAL_CACHES) for name in caches
    ):
        raise GuardError("List supported cache names in a cache_cleanup JSON array.")
    worktree_cleanup = data.get("worktree_cleanup", {})
    if not isinstance(worktree_cleanup, dict) or worktree_cleanup.keys() - {
        "enabled", "roots", "force_idle_days"
    } or type(worktree_cleanup.get("enabled", False)) is not bool:
        raise GuardError("Use worktree_cleanup.enabled boolean, optional roots array, and optional force_idle_days.")
    force_idle_days = worktree_cleanup.get("force_idle_days")
    if force_idle_days is not None and (type(force_idle_days) is not int or force_idle_days < 1):
        raise GuardError("Set worktree_cleanup.force_idle_days to a positive integer.")
    roots = worktree_cleanup.get("roots", [])
    if not isinstance(roots, list) or any(not isinstance(entry, str) or not entry for entry in roots):
        raise GuardError("List worktree_cleanup.roots in a JSON array of paths.")
    containers = data.get("containers", {})
    if not isinstance(containers, dict) or containers.keys() - {
        "enabled", "prune_stopped", "prune_test_images", "runtime"
    } or any(
        type(containers.get(key, False)) is not bool for key in ("enabled", "prune_stopped", "prune_test_images")
    ):
        raise GuardError(
            "Use containers.enabled, prune_stopped, and prune_test_images booleans and an optional runtime."
        )
    if containers.get("runtime", "docker") not in ("docker", "podman"):
        raise GuardError("Set containers.runtime to docker or podman.")
    return workspace, minimum * GIB, target * GIB, projects, cargo, generated, data


def free_bytes(workspace):
    volume = os.statvfs(workspace)
    return volume.f_bavail * volume.f_frsize


def memory_used_pct():
    try:
        if sys.platform == "darwin":
            value = subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level"],
                                            text=True, stderr=subprocess.DEVNULL, timeout=1)
            free = int(value)
            return 100 - free if 0 <= free <= 100 else None
        if sys.platform.startswith("linux"):
            values = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                key, _, value = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    values[key] = int(value.split()[0])
            total, available = values["MemTotal"], values["MemAvailable"]
            if 0 <= available <= total and total > 0:
                return (total - available) * 100 // total
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError):
        pass
    return None


def memory_message(limit, *, status=False, show_processes=True):
    if limit is None:
        return ""
    used = memory_used_pct()
    if used is None:
        return "Memory usage is unavailable." if status else ""
    if used <= limit:
        return f"Memory use is {used}% (warning above {limit}%)." if status else ""
    warning = f"Memory use is high ({used}%, threshold {limit}%). Avoid parallel builds and starting containers."
    if not show_processes:
        return warning
    try:
        listing = subprocess.check_output(["ps", "-axo", "rss=,comm="], text=True, timeout=1)
    except (OSError, subprocess.SubprocessError):
        return warning
    processes = []
    for line in listing.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdecimal():
            name = re.sub(r"[^\w. +()-]", "?", Path(parts[1]).name)[:80]
            processes.append((int(parts[0]), name))
    if processes:
        largest = ", ".join(f"{name} ({rss / 1024:.0f} MiB)" for rss, name in sorted(processes, reverse=True)[:5])
        return f"{warning} Largest by RSS: {largest}."
    return warning


@contextmanager
def due(path, seconds):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        previous = os.fstat(fd)
        fresh = previous.st_size and 0 <= time.time() - previous.st_mtime < seconds
        yield None if fresh else fd
    finally:
        os.close(fd)


def notify_cleanup(path, workspace, minimum, data, result="", *, manual=False):
    if not data.get("notify", False):
        return
    cooldown = nullcontext() if manual else due(path.with_name("notification.lock"),
                                                  data.get("notify_cooldown_min", 30) * 60)
    with cooldown as fd:
        if not manual and fd is None:
            return
        free = free_bytes(workspace)
        disk = f"Workspace volume has {free / GIB:.1f} GiB free." if free < minimum else ""
        memory = memory_message(data.get("max_mem_used_pct"), show_processes=False)
        message = "\n".join(filter(None, (result, disk, memory)))
        if not message:
            return
        if sys.platform == "darwin":
            command = ["/usr/bin/osascript", "-e", "on run argv", "-e",
                       'display notification (item 1 of argv) with title "Workspace Storage Guard"',
                       "-e", "end run", message]
        elif sys.platform.startswith("linux"):
            command = ["notify-send", "Workspace Storage Guard", message]
        else:
            return
        subprocess.run(command, check=True, timeout=5, capture_output=True)
        if not manual:
            os.pwrite(fd, b"\n", 0)


def cargo_busy():
    result = subprocess.run(
        ["pgrep", "-x", "cargo|rustc|rustdoc"], stdout=subprocess.DEVNULL, timeout=5
    )
    if result.returncode not in (0, 1):
        raise GuardError("Could not check for running Cargo or Rust compiler processes.")
    return result.returncode == 0


def format_bytes(size):
    if size >= GIB:
        return f"{size / GIB:.1f} GiB"
    if size >= MIB:
        return f"{size / MIB:.1f} MiB"
    if size >= KIB:
        return f"{size / KIB:.0f} KiB"
    return f"{size} B"


def reclaimed_suffix(before, after):
    return f" (+{format_bytes(after - before)})" if after > before else ""


def inspect_worktree(directory, filesystem):
    if not directory.is_dir():
        if directory.is_symlink():
            return None, "path contains a symlink"
        return None, "not a directory" if directory.exists() else "does not exist"
    if directory.resolve() != directory:
        return None, "path contains a symlink"
    if directory.stat().st_dev != filesystem:
        return None, "on a different filesystem"
    git = ["git", "--no-optional-locks"]
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    ignored = subprocess.run(
        [*git, "check-ignore", "-q", "--", f"./{directory.name}/"],
        cwd=directory.parent, env=env, stderr=subprocess.DEVNULL, timeout=5,
    )
    if ignored.returncode != 0:
        reason = "not ignored by Git" if ignored.returncode == 1 else "outside a Git worktree"
        return None, reason
    tracked = subprocess.check_output(
        [*git, "ls-files", "-z", "--", f":(icase,literal){directory.name}"],
        cwd=directory.parent, env=env, timeout=5,
    )
    if tracked:
        return None, "contains Git-tracked files"
    root = subprocess.check_output(
        [*git, "rev-parse", "--show-toplevel"], cwd=directory.parent, env=env, timeout=5,
    )
    return Path(os.fsdecode(root.removesuffix(b"\n"))).resolve(), None


def disposable_worktree(directory, filesystem):
    root, _ = inspect_worktree(directory, filesystem)
    return root


def has_cache_tag(directory):
    tag = directory / "CACHEDIR.TAG"
    if not tag.is_file() or tag.is_symlink():
        return False
    with tag.open("rb") as file:
        return file.readline(64).rstrip() == b"Signature: 8a477f597d28d172789f06886806bc55"


def inspect_cargo(project, filesystem):
    manifest = project / "Cargo.toml"
    has_manifest = manifest.is_file() and not manifest.is_symlink()
    root, reason = inspect_worktree(project / "target/debug", filesystem)
    if root is None:
        if reason == "does not exist" and not has_manifest:
            return False, "missing Cargo.toml"
        return False, f"target/debug {reason}"
    if not has_manifest:
        return False, "missing Cargo.toml"
    if not has_cache_tag(project / "target"):
        return False, "target is missing a valid CACHEDIR.TAG"
    return True, None


def eligible(project, filesystem):
    ok, _ = inspect_cargo(project, filesystem)
    return ok


IGNORED_BUILD_DIRS = ("target", "node_modules", ".next", ".build", ".venv")


def default_worktree_roots(workspace):
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    roots = [codex_home / "worktrees"]
    if workspace.is_dir():
        claude_root = workspace / ".claude/worktrees"
        if claude_root.is_dir():
            roots.append(claude_root)
        try:
            for child in workspace.iterdir():
                candidate = child / ".claude/worktrees"
                if child.is_dir() and not child.is_symlink() and candidate.is_dir():
                    roots.append(candidate)
        except OSError:
            pass
    return list(dict.fromkeys(roots))


def discover_worktrees(workspace, roots=()):
    search_roots = [Path(root).expanduser() for root in roots] if roots else default_worktree_roots(workspace)
    found = []
    for root in search_roots:
        if not root.is_dir() or root.is_symlink():
            continue
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir() and not entry.is_symlink() and (entry / ".git").exists():
                found.append(entry)
    return found


SKIP_REPO_WALK_DIRS = frozenset({".git", *IGNORED_BUILD_DIRS})


def discover_git_repos(workspace, deadline, max_depth=4):
    repos = []

    def walk(directory, depth):
        if time.monotonic() >= deadline or depth > max_depth:
            return
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            return
        for entry in entries:
            if time.monotonic() >= deadline:
                return
            if not entry.is_dir() or entry.is_symlink():
                continue
            if (entry / ".git").exists():
                repos.append(entry)
                continue
            if entry.name not in SKIP_REPO_WALK_DIRS and depth < max_depth:
                walk(entry, depth + 1)

    if workspace.is_dir():
        walk(workspace, 1)
    return repos


def scan_repo_ignored_summary(workspace, deadline):
    if not workspace.is_dir() or shutil.which("git") is None:
        return []
    discovered = discover_git_repos(workspace, deadline)
    if not discovered:
        return []

    def inspect_repo(repo):
        if time.monotonic() >= deadline:
            return None
        total = 0
        details = []
        for name in IGNORED_BUILD_DIRS:
            candidate = repo / name
            if not candidate.is_dir() or candidate.is_symlink():
                continue
            try:
                ignored = subprocess.run(
                    ["git", "-C", str(repo), "check-ignore", "-q", "--", name],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=min(2, max(0.1, deadline - time.monotonic())),
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if ignored.returncode != 0:
                continue
            size = directory_bytes(candidate, deadline)
            if size:
                total += size
                details.append(f"{name} {format_bytes(size)}")
        if total > 0:
            return total, str(repo.relative_to(workspace)), ", ".join(details)
        return None

    with ThreadPoolExecutor(max_workers=min(6, len(discovered))) as executor:
        repos = [item for item in executor.map(inspect_repo, discovered) if item is not None]
    if not repos:
        return []
    lines = ["", "Git repositories with ignored build/dependency output:"]
    lines.extend(
        f"- {name}: {format_bytes(total)} ({detail})"
        for total, name, detail in sorted(repos, reverse=True)[:10]
    )
    return lines


def suggest_config(workspace, existing_projects=(), existing_generated=(), deadline=None):
    deadline = deadline or (time.monotonic() + 30)
    existing_proj_set = {Path(p).as_posix() for p in existing_projects}
    existing_gen_set = {Path(p).as_posix() for p in existing_generated}
    suggested_cargo = []
    suggested_disposable = []
    has_git = shutil.which("git") is not None
    for repo in discover_git_repos(workspace, deadline):
        if time.monotonic() >= deadline:
            break
        rel_repo = repo.relative_to(workspace).as_posix()
        if (repo / "Cargo.toml").is_file() and (repo / "target").is_dir() and rel_repo not in existing_proj_set:
            suggested_cargo.append(rel_repo)
        if not has_git:
            continue
        for name in ("node_modules", ".next", ".build", ".venv"):
            candidate = repo / name
            if not candidate.is_dir() or candidate.is_symlink():
                continue
            rel_path = f"{rel_repo}/{name}"
            if rel_path in existing_gen_set:
                continue
            ignored = subprocess.run(
                ["git", "-C", str(repo), "check-ignore", "-q", "--", name],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=min(2, max(0.1, deadline - time.monotonic())),
            )
            if ignored.returncode == 0:
                suggested_disposable.append(rel_path)
    return json.dumps({
        "cargo_projects": suggested_cargo,
        "disposable_paths": suggested_disposable,
    }, indent=2)


def scan_worktrees_summary(workspace, deadline):
    worktrees = discover_worktrees(workspace)
    if not worktrees:
        return []
    items = []
    for path in worktrees:
        if time.monotonic() >= deadline:
            break
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        size = directory_bytes(path, deadline)
        items.append((mtime, size, path))
    if not items:
        return []
    lines = ["", "AI worktrees (oldest first):"]
    for mtime, size, path in sorted(items, key=lambda item: item[0])[:20]:
        age_days = max(0, int((time.time() - mtime) // 86400))
        size_text = format_bytes(size) if size is not None else "size unavailable"
        lines.append(f"- {path} ({size_text}, {age_days}d since modified)")
    return lines


def scan(workspace, depth=2):
    progress = sys.stderr.isatty()
    if progress:
        started = time.monotonic()
        finished = threading.Event()

        def show_progress():
            while not finished.wait(5):
                print(f"\rScanning workspace... {int(time.monotonic() - started)}s elapsed",
                      end="", file=sys.stderr, flush=True)

        print("Scanning workspace... 0s elapsed", end="", file=sys.stderr, flush=True)
        worker = threading.Thread(target=show_progress, daemon=True)
        worker.start()
    try:
        output = subprocess.check_output(["du", "-kx", "-d", str(depth), str(workspace)], text=True)
    finally:
        if progress:
            finished.set()
            worker.join()
            print(file=sys.stderr)
    sizes = []
    for line in output.splitlines():
        blocks, separator, path = line.partition("\t")
        if separator and blocks.isdecimal():
            sizes.append((int(blocks), path))
    lines = [
        f"{blocks / 1024 ** 2:8.2f} GiB  {path}"
        for blocks, path in sorted(sizes, reverse=True)[:20]
    ]
    if depth >= 1:
        summary_deadline = time.monotonic() + 10
        lines.extend(scan_repo_ignored_summary(workspace, summary_deadline))
        lines.extend(scan_worktrees_summary(workspace, summary_deadline))
    return "\n".join(lines)


def lsof_cwd_snapshot(deadline):
    return subprocess.check_output(
        ["lsof", "-a", "-u", str(os.getuid()), "-d", "cwd", "-F0n"],
        timeout=min(5, max(0, deadline - time.monotonic())),
    )


def check_generated(directory, filesystem, deadline, cwd_snapshot=None):
    root, reason = inspect_worktree(directory, filesystem)
    if root is None:
        return None, reason
    if cwd_snapshot is None:
        cwd_snapshot = lsof_cwd_snapshot(deadline)
    if isinstance(cwd_snapshot, Exception):
        raise GuardError("Could not check for processes working in this Git checkout.") from cwd_snapshot
    cwd_fields = cwd_snapshot.split(b"\0")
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
        first = Path(os.fsdecode(keep.splitlines()[0])).name.casefold()
        if first == ".git":
            raise GuardError("Contains Git metadata.")
        raise GuardError("Contains files modified in the past 24 hours.")
    return find, None


def clean_generated(directory, filesystem, deadline, cwd_snapshot=None):
    find, _ = check_generated(directory, filesystem, deadline, cwd_snapshot)
    if find is None:
        return False
    # shortcut: an independent process can reopen this cache after the check, coordinate if needed.
    subprocess.run([*find, "-depth", "-delete"], check=True, capture_output=True, text=True,
                   timeout=max(0, deadline - time.monotonic()))
    return True


def run_local(command, deadline, *, limit=8, cwd="/", env=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GuardError("Cleanup reached its time limit. Retry to continue.")
    return subprocess.check_output(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, text=True,
                                   errors="replace", stderr=subprocess.PIPE, timeout=min(remaining, limit))


def directory_bytes(directory, deadline):
    try:
        output = run_local(["du", "-Pskx", "--", str(directory)], deadline, limit=15)
    except (OSError, subprocess.SubprocessError):
        return None
    blocks, separator, _ = output.partition("\t")
    return int(blocks) * KIB if separator and blocks.strip().isdecimal() else None


def user_cache_root(home=None):
    base = home or Path.home()
    if sys.platform == "darwin":
        return base / "Library/Caches"
    return Path(os.environ.get("XDG_CACHE_HOME") or base / ".cache").expanduser()


def directory_cache_paths(name, home=None):
    base = home or Path.home()
    if name == "codex-desktop":
        if sys.platform != "darwin":
            return []
        profiles = (
            base / "Library/Caches/Codex/Default",
            base / "Library/Caches/Codex/Default/Partitions/codex-browser-app",
        )
        return [profile / sub for profile in profiles for sub in ("Cache", "Code Cache", "GPUCache", "DawnGraphiteCache")]
    if name == "claude-desktop":
        profile = (base / "Library/Application Support/Claude" if sys.platform == "darwin"
                   else Path(os.environ.get("XDG_CONFIG_HOME") or base / ".config").expanduser() / "Claude")
        return [profile / sub for sub in ("Cache", "Code Cache", "GPUCache", "DawnGraphiteCache")]
    root = user_cache_root(base)
    return [root / subdir for subdir in DIRECTORY_CACHES[name]]


def list_removable_simulator_runtimes(deadline):
    if sys.platform != "darwin":
        return [], "macOS only"
    xcrun = shutil.which("xcrun")
    if not xcrun:
        return [], "xcrun is unavailable"
    try:
        run_local([xcrun, "--find", "simctl"], deadline)
        runtimes_raw = run_local([xcrun, "simctl", "runtime", "list", "-j"], deadline, limit=15)
        devices_raw = run_local([xcrun, "simctl", "list", "devices", "-j"], deadline, limit=15)
        runtimes_data = json.loads(runtimes_raw)
        devices_data = json.loads(devices_raw).get("devices", {})
    except (GuardError, OSError, ValueError, subprocess.SubprocessError) as error:
        return [], f"could not inspect simulator runtimes: {error}"
    removable = []
    for image in runtimes_data.values():
        if not isinstance(image, dict):
            continue
        identifier = image.get("identifier", "")
        runtime_id = image.get("runtimeIdentifier")
        if not (image.get("deletable") and image.get("state") == "Ready" and runtime_id):
            continue
        try:
            uuid.UUID(identifier)
        except (TypeError, ValueError):
            continue
        if devices_data.get(runtime_id):
            continue
        platform = image.get("platformIdentifier", "").replace("com.apple.platform.", "").replace("simulator", "")
        platform_name = {"iphone": "iOS", "appletv": "tvOS", "watch": "watchOS", "xr": "visionOS"}.get(
            platform, "Simulator"
        )
        title = f"{platform_name} {image.get('version', '')}".strip()
        size = image.get("sizeBytes") if isinstance(image.get("sizeBytes"), int) else 0
        removable.append((identifier, title, size))
    return removable, None


def scan_caches(deadline):
    sizes, unavailable = [], []
    home = Path.home()
    cargo_home = Path(os.environ.get("CARGO_HOME") or home / ".cargo").expanduser()
    paths = {
        "cargo-registry": cargo_home / "registry",
        "cargo-git": cargo_home / "git",
    }
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser()
    if codex_home.is_dir():
        paths["codex-storage"] = codex_home
    claude_projects = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude").expanduser() / "projects"
    if claude_projects.is_dir():
        paths["claude-projects"] = claude_projects
    copilot_sessions = Path(os.environ.get("COPILOT_HOME") or home / ".copilot").expanduser() / "session-state"
    if copilot_sessions.is_dir():
        paths["copilot-sessions"] = copilot_sessions
    wsg_cache = (home / "Library/Caches/workspace-storage-guard" if sys.platform == "darwin"
                 else user_cache_root(home) / "workspace-storage-guard")
    if wsg_cache.is_dir():
        paths["wsg-self-cache"] = wsg_cache
    if sys.platform == "darwin":
        paths["xcode-derived-data"] = home / "Library/Developer/Xcode/DerivedData"
        sim_caches = home / "Library/Developer/CoreSimulator/Caches"
        if sim_caches.is_dir():
            paths["xcode-simulator-caches"] = sim_caches
    scan_env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1")

    def resolve_cache_cmd(item):
        name, command = item
        executable = shutil.which(command[0])
        if not executable:
            return name, None, f"{name}: tool unavailable"
        try:
            output = run_local([executable, *command[1:]], deadline, cwd=home, env=scan_env).strip()
            path = Path(output)
            if not output or not path.is_absolute():
                raise ValueError("invalid cache path")
            return name, path, None
        except (GuardError, OSError, ValueError, subprocess.SubprocessError):
            return name, None, f"{name}: cache path unavailable"

    def measure_single_path(item):
        name, path = item
        try:
            if not path.is_absolute():
                raise ValueError("relative cache path")
            if not path.is_dir():
                return None, f"{name}: directory unavailable"
            size = directory_bytes(path.resolve(), deadline)
            if size is None:
                return None, f"{name}: size unavailable"
            return (size, name, path), None
        except (GuardError, OSError, RuntimeError, ValueError):
            return None, f"{name}: size unavailable"

    def measure_dir_group(name):
        existing = [path for path in directory_cache_paths(name, home) if path.is_dir()]
        if not existing:
            return None
        total = 0
        measured = False
        for path in existing:
            try:
                size = directory_bytes(path.resolve(), deadline)
                if size is not None:
                    total += size
                    measured = True
            except (GuardError, OSError, RuntimeError):
                pass
        if measured:
            return total, name, ", ".join(str(p) for p in existing)
        return None

    with ThreadPoolExecutor(max_workers=8) as executor:
        runtime_future = (
            executor.submit(list_removable_simulator_runtimes, deadline)
            if sys.platform == "darwin" else None
        )
        for name, path, error in executor.map(resolve_cache_cmd, CACHE_SCAN_COMMANDS.items()):
            if error:
                unavailable.append(error)
            else:
                paths[name] = path
        path_futures = list(executor.map(measure_single_path, paths.items()))
        group_futures = list(executor.map(measure_dir_group, (*DIRECTORY_CACHES, *AI_DESKTOP_CACHES)))
        if runtime_future is not None:
            runtimes, _ = runtime_future.result()
            if runtimes:
                total_runtime_bytes = sum(size for _, _, size in runtimes)
                summary = ", ".join(title for _, title, _ in runtimes)
                sizes.append((total_runtime_bytes, "xcode-unused-runtimes", summary))

    for measured_item, error in path_futures:
        if error:
            unavailable.append(error)
        elif measured_item is not None:
            sizes.append(measured_item)
    for group_item in group_futures:
        if group_item is not None:
            sizes.append(group_item)

    extra_groups = {
        "asdf-go-mod-caches": sorted(home.glob(".asdf/installs/golang/*/packages/pkg/mod")),
        "litellm-backups": [
            path for path in (
                home / ".config/litellm/backups",
                *sorted(home.glob(".config/litellm/*/backups")),
            ) if path.is_dir()
        ],
    }
    for extra_name, extra_paths in extra_groups.items():
        existing = [p for p in extra_paths if p.is_dir()]
        if not existing:
            continue
        total = 0
        measured = False
        for path in existing:
            try:
                size = directory_bytes(path.resolve(), deadline)
                if size is not None:
                    total += size
                    measured = True
            except (GuardError, OSError, RuntimeError):
                pass
        if measured:
            sizes.append((total, extra_name, ", ".join(str(p) for p in existing)))

    lines = ["Developer cache disk usage (sizes are not necessarily reclaimable):"]
    lines.extend(f"- {name}: {format_bytes(size)} ({path})" for size, name, path in sorted(sizes, reverse=True))
    lines.extend(f"- {item}" for item in unavailable)
    return "\n".join(lines)


def ps_command_snapshot(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GuardError("cleanup reached its time limit.")
    result = subprocess.run(["ps", "-axo", "command="], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, check=True, timeout=min(5, remaining))
    return result.stdout.splitlines()


def check_active_work(name, deadline, ps_snapshot=None):
    pattern = ACTIVE_WORK.get(name)
    if not pattern:
        return
    if ps_snapshot is None:
        try:
            ps_snapshot = ps_command_snapshot(deadline)
        except (GuardError, OSError, subprocess.SubprocessError) as error:
            raise GuardError(f"Could not check active work for {name}: {error}") from error
    elif isinstance(ps_snapshot, Exception):
        raise GuardError(f"Could not check active work for {name}: {ps_snapshot}") from ps_snapshot
    if any(re.match(pattern, line.strip()) for line in ps_snapshot):
        raise GuardError(f"Active {name} work is running. Retry when it finishes.")


def measured_suffix(measured, before, after):
    if measured:
        return f" (+{format_bytes(measured)})"
    return reclaimed_suffix(before, after)


def resolve_uv_cache(executable, deadline, cwd, env):
    cache = Path(run_local([executable, "cache", "dir"], deadline, cwd=cwd, env=env).rstrip("\r\n"))
    if not cache.is_absolute():
        raise GuardError("Could not resolve uv's cache directory.")
    cache = cache.resolve()
    if Path(sys.prefix).resolve().is_relative_to(cache):
        raise GuardError("The uv cache contains the running guard. Use a guard installation outside that cache.")
    if not has_cache_tag(cache):
        if cache.is_dir() and any(cache.iterdir()):
            raise GuardError("The uv cache directory is missing a valid cache tag.")
        return None
    return cache


def resolve_go_modcache(executable, deadline, cwd, env):
    cache = Path(run_local([executable, "env", "GOMODCACHE"], deadline, cwd=cwd, env=env).rstrip("\r\n"))
    if not cache.is_absolute():
        raise GuardError("Could not resolve Go module cache directory.")
    if cache.is_symlink() or (cache.exists() and cache.resolve() != cache):
        raise GuardError("Go module cache path contains a symlink.")
    home = Path.home().resolve()
    if not cache.is_relative_to(home) or cache.parts[-2:] != ("pkg", "mod"):
        raise GuardError("Go module cache must be a pkg/mod directory inside the home directory.")
    if not cache.is_dir():
        return None
    return cache


def inspect_derived_data(filesystem, deadline):
    if sys.platform != "darwin":
        return None, "macOS only"
    directory = Path.home().resolve() / "Library/Developer/Xcode/DerivedData"
    if directory.is_symlink() or (directory.exists() and directory.resolve() != directory):
        return None, "DerivedData path contains a symlink"
    if not directory.is_dir():
        return None, "DerivedData does not exist"
    info = directory.stat()
    if info.st_dev != filesystem:
        return None, "DerivedData is on a different filesystem"
    if info.st_uid != os.getuid():
        return None, "DerivedData is not owned by the current user"
    busy = subprocess.run(["pgrep", "-x", "Xcode|xcodebuild|XCBBuildService|swift-build|swift-frontend"],
                          stdout=subprocess.DEVNULL, timeout=min(5, max(0, deadline - time.monotonic())))
    if busy.returncode != 1:
        raise GuardError("Could not confirm that Xcode and Swift builds are idle.")
    find = ["find", "-P", str(directory), "-xdev"]
    keep = run_local([*find, "(", "-iname", ".git", "-o", "!", "-uid", str(os.getuid()),
                      "-o", "-mmin", "-1440", ")", "-print", "-quit"], deadline, limit=30)
    if keep:
        raise GuardError("DerivedData contains Git metadata, foreign-owned files, or recent changes.")
    return directory, None


def inspect_simulator_caches(filesystem, deadline):
    if sys.platform != "darwin":
        return None, "macOS only"
    directory = Path.home().resolve() / "Library/Developer/CoreSimulator/Caches"
    if directory.is_symlink() or (directory.exists() and directory.resolve() != directory):
        return None, "Simulator cache path contains a symlink"
    if not directory.is_dir():
        return None, "Simulator caches do not exist"
    info = directory.stat()
    if info.st_dev != filesystem:
        return None, "Simulator caches are on a different filesystem"
    if info.st_uid != os.getuid():
        return None, "Simulator caches are not owned by the current user"
    busy = subprocess.run(["pgrep", "-x", "Xcode|Simulator|com.apple.CoreSimulator.CoreSimulatorService"],
                          stdout=subprocess.DEVNULL, timeout=min(5, max(0, deadline - time.monotonic())))
    if busy.returncode != 1:
        raise GuardError("Quit Xcode and Simulator before cleaning simulator caches.")
    return directory, None


def inspect_directory_cache(name, filesystem, deadline, ps_snapshot=None):
    check_active_work(name, deadline, ps_snapshot=ps_snapshot)
    existing = []
    for path in directory_cache_paths(name):
        if path.is_symlink() or (path.exists() and path.resolve() != path):
            continue
        if not path.is_dir():
            continue
        info = path.stat()
        if info.st_dev != filesystem or info.st_uid != os.getuid():
            continue
        existing.append(path)
    if not existing:
        return [], f"{name} cache directory does not exist"
    return existing, None


def format_cache_error(name, details):
    text = (details or "").strip()
    if name == "homebrew" and ("Could not cleanup old kegs!" in text or "Fix your permissions on:" in text):
        marker = text.rfind("Error:")
        snippet = text[marker:].strip() if marker != -1 else text[-400:]
        return f"{snippet[:400]} (hint: fix ownership with sudo chown -R and re-run brew cleanup)"
    marker = text.rfind("Error:")
    if marker != -1:
        return text[marker:].strip()[:400]
    return text[-400:]


def clean_cache(name, filesystem, deadline):
    if name in CACHE_COMMANDS:
        tool, *args = CACHE_COMMANDS[name]
        executable = shutil.which(tool)
        if not executable:
            return False
        if name == "xcode-unavailable-simulators":
            if sys.platform != "darwin":
                return False
            try:
                run_local([executable, "--find", "simctl"], deadline)
            except subprocess.CalledProcessError:
                return False
        cwd = Path.home()
        env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1")
        if name == "uv":
            cache = resolve_uv_cache(executable, deadline, cwd, env)
            if cache is None:
                return False
            args.extend(("--cache-dir", str(cache)))
        elif name == "go-modules":
            if resolve_go_modcache(executable, deadline, cwd, env) is None:
                return False
        # shortcut: work can start after this check, coordinate processes if this becomes frequent.
        check_active_work(name, deadline)
        limit = 120 if name == "go-modules" else 30
        run_local([executable, *args], deadline, limit=limit, cwd=cwd, env=env)
        return True

    if name == "xcode-unused-runtimes":
        runtimes, _ = list_removable_simulator_runtimes(deadline)
        if not runtimes:
            return False
        busy = subprocess.run(["pgrep", "-x", "Xcode|Simulator|xcodebuild|XCBBuildService"],
                              stdout=subprocess.DEVNULL, timeout=min(5, max(0, deadline - time.monotonic())))
        if busy.returncode != 1:
            raise GuardError("Quit Xcode and Simulator before removing simulator runtimes.")
        xcrun = shutil.which("xcrun")
        cleaned_any = False
        for identifier, _, _ in runtimes:
            preview = run_local([xcrun, "simctl", "runtime", "delete", identifier, "--dry-run"], deadline, limit=30)
            if "Would delete" in preview and identifier.lower() in preview.lower():
                run_local([xcrun, "simctl", "runtime", "delete", identifier], deadline, limit=60)
                cleaned_any = True
        return cleaned_any

    if name in (*DIRECTORY_CACHES, *AI_DESKTOP_CACHES):
        directories, _ = inspect_directory_cache(name, filesystem, deadline)
        if not directories:
            return False
        for directory in directories:
            run_local(["find", "-P", str(directory), "-xdev", "-depth", "-mindepth", "1", "-delete"],
                      deadline, limit=30)
        return True

    inspector = inspect_simulator_caches if name == "xcode-simulator-caches" else inspect_derived_data
    directory, _ = inspector(filesystem, deadline)
    if directory is None:
        return False
    # shortcut: a build can start after the checks, coordinate builds if this becomes frequent.
    run_local(["find", "-P", str(directory), "-xdev", "-depth", "-mindepth", "1", "-delete"], deadline, limit=30)
    return True


def preview_cache(name, filesystem, deadline, ps_snapshot=None):
    if name in CACHE_COMMANDS:
        tool, *args = CACHE_COMMANDS[name]
        executable = shutil.which(tool)
        if not executable:
            return f"Skipped cache {name}: {tool} is unavailable."
        try:
            check_active_work(name, deadline, ps_snapshot=ps_snapshot)
        except GuardError as error:
            return f"Skipped cache {name}: {error}"
        if name == "xcode-unavailable-simulators":
            if sys.platform != "darwin":
                return "Skipped cache xcode-unavailable-simulators: macOS only."
            try:
                run_local([executable, "--find", "simctl"], deadline)
            except subprocess.CalledProcessError:
                return "Skipped cache xcode-unavailable-simulators: simctl is unavailable."
            return "Would clean cache xcode-unavailable-simulators (xcrun simctl delete unavailable)."
        if name == "uv":
            cwd = Path.home()
            env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1")
            try:
                cache = resolve_uv_cache(executable, deadline, cwd, env)
            except (GuardError, OSError, subprocess.SubprocessError) as error:
                details = getattr(error, "stderr", None) or str(error)
                return f"Skipped cache uv: {details.strip()[-400:]}"
            if cache is None:
                return "Skipped cache uv: cache directory is empty or absent."
            size = directory_bytes(cache, deadline)
            detail = f" ({format_bytes(size)})" if size is not None else ""
            return f"Would clean cache uv{detail}."
        if name == "go-modules":
            cwd = Path.home()
            env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1")
            try:
                cache = resolve_go_modcache(executable, deadline, cwd, env)
            except (GuardError, OSError, subprocess.SubprocessError) as error:
                details = getattr(error, "stderr", None) or str(error)
                return f"Skipped cache go-modules: {details.strip()[-400:]}"
            if cache is None:
                return "Skipped cache go-modules: cache directory is absent."
            size = directory_bytes(cache, deadline)
            detail = f" ({format_bytes(size)})" if size is not None else ""
            return f"Would clean cache go-modules{detail}."
        detail = ""
        if name in CACHE_PATH_COMMANDS:
            try:
                path = Path(run_local([executable, *CACHE_PATH_COMMANDS[name]], deadline,
                                      cwd=Path.home(), env=dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1")).strip())
                size = directory_bytes(path, deadline) if path.is_absolute() and path.is_dir() else None
                if size is not None:
                    detail = f"; cache size {format_bytes(size)}, not necessarily all reclaimable"
            except (GuardError, OSError, subprocess.SubprocessError):
                pass
        return f"Would clean cache {name} ({' '.join((tool, *args))}{detail})."

    if name == "xcode-unused-runtimes":
        runtimes, reason = list_removable_simulator_runtimes(deadline)
        if reason:
            return f"Skipped cache xcode-unused-runtimes: {reason}."
        if not runtimes:
            return "Skipped cache xcode-unused-runtimes: no removable unused simulator runtimes."
        busy = subprocess.run(["pgrep", "-x", "Xcode|Simulator|xcodebuild|XCBBuildService"],
                              stdout=subprocess.DEVNULL, timeout=min(5, max(0, deadline - time.monotonic())))
        if busy.returncode != 1:
            return "Skipped cache xcode-unused-runtimes: Quit Xcode and Simulator before removing simulator runtimes."
        total = sum(size for _, _, size in runtimes)
        titles = ", ".join(title for _, title, _ in runtimes)
        return f"Would clean cache xcode-unused-runtimes ({format_bytes(total)}: {titles})."

    if name in (*DIRECTORY_CACHES, *AI_DESKTOP_CACHES):
        try:
            directories, reason = inspect_directory_cache(name, filesystem, deadline, ps_snapshot=ps_snapshot)
        except (GuardError, OSError, subprocess.SubprocessError) as error:
            details = getattr(error, "stderr", None) or str(error)
            return f"Skipped cache {name}: {details.strip()[-400:]}"
        if not directories:
            return f"Skipped cache {name}: {reason}."
        sizes = [s for s in (directory_bytes(d, deadline) for d in directories) if s is not None]
        detail = f" ({format_bytes(sum(sizes))})" if sizes else ""
        return f"Would clean cache {name}{detail}."

    inspector = inspect_simulator_caches if name == "xcode-simulator-caches" else inspect_derived_data
    try:
        directory, reason = inspector(filesystem, deadline)
    except (GuardError, OSError, subprocess.SubprocessError) as error:
        details = getattr(error, "stderr", None) or str(error)
        return f"Skipped cache {name}: {details.strip()[-400:]}"
    if directory is None:
        return f"Skipped cache {name}: {reason}."
    size = directory_bytes(directory, deadline)
    detail = f" ({format_bytes(size)})" if size is not None else ""
    return f"Would clean cache {name}{detail}."


def local_docker(deadline):
    # A host override can route requests independently of the context metadata.
    docker = shutil.which("docker")
    if not docker or os.environ.get("DOCKER_HOST"):
        return None
    try:
        context = run_local([docker, "context", "show"], deadline).strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", context):
            return None
        endpoint = run_local([docker, "context", "inspect", "--format",
                              "{{.Endpoints.docker.Host}}", context], deadline).strip()
        if not endpoint.startswith("unix:///"):
            return None
        socket = Path(endpoint.removeprefix("unix://")).resolve(strict=True)
        if not stat.S_ISSOCK(socket.stat().st_mode):
            return None
    except (OSError, GuardError, subprocess.SubprocessError):
        return None
    vm = []
    restart = ""
    if sys.platform == "darwin":
        home = Path.home().resolve()
        if socket == (home / ".kiri/run/docker.sock").resolve():
            restart = "Kiri"
        elif socket == home / ".docker/run/docker.sock":
            restart = "Docker Desktop"
        elif socket == home / ".orbstack/run/docker.sock":
            restart = "OrbStack"
        elif socket == home / ".rd/docker.sock":
            restart = "Rancher Desktop"
            rdctl = shutil.which("rdctl") or shutil.which("rdctl", path=str(home / ".rd/bin"))
            if rdctl:
                vm = [rdctl, "shell"]
        else:
            colima_home = Path(os.environ.get("COLIMA_HOME") or home / ".colima")
            if not colima_home.is_absolute() or not colima_home.is_dir():
                colima_home = home / ".colima"
                config_home = os.environ.get("XDG_CONFIG_HOME")
                if not colima_home.is_dir() and config_home and Path(config_home).is_absolute():
                    colima_home = Path(config_home) / "colima"
            profile = socket.parent.name
            if (socket.name == "docker.sock" and socket.parent.parent == colima_home.resolve()
                    and re.fullmatch(r"[a-zA-Z0-9][\w.-]*", profile)):
                restart = "Colima"
                if colima := shutil.which("colima"):
                    vm = [colima, "--profile", profile, "ssh", "--"]
    # Use the inspected local socket even if the context is switched or edited mid-run.
    return [docker, "--host", f"unix://{socket}"], vm, restart


def local_container_runtime(engine, deadline):
    if engine == "docker":
        return local_docker(deadline)

    podman = shutil.which("podman")
    if not podman or os.environ.get("CONTAINER_HOST") or os.environ.get("CONTAINER_CONNECTION"):
        return None
    if sys.platform.startswith("linux"):
        return [podman, "--remote=false"], [], ""
    if sys.platform != "darwin":
        return None
    try:
        machines = json.loads(run_local([podman, "machine", "list", "--format", "json"], deadline))
        (name,) = (machine["Name"] for machine in machines if machine["Running"] is True)
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
            return None
        endpoint = run_local([podman, "machine", "inspect", "--format",
                              "{{.ConnectionInfo.PodmanSocket.Path}}", name], deadline).strip()
        socket = Path(endpoint)
        if not socket.is_absolute() or not stat.S_ISSOCK(socket.stat().st_mode):
            return None
    except (OSError, GuardError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None
    return [podman, "--url", f"unix://{socket}"], [podman, "machine", "ssh", name], f"Podman machine {name}"


def run_container(command, deadline, **kwargs):
    try:
        return run_local(command, deadline, **kwargs)
    except subprocess.CalledProcessError as error:
        if any("read-only file system" in (output or "").casefold() for output in (error.stderr, error.stdout)):
            raise ReadOnlyContainerStore from error
        raise


def container_data_root(cli, engine, deadline):
    root_format = "{{.Store.GraphRoot}}" if engine == "podman" else "{{.DockerRootDir}}"
    try:
        root = run_container([*cli, "info", "--format", root_format], deadline).strip()
        if re.fullmatch(r"/[a-zA-Z0-9._/-]+", root) and ".." not in Path(root).parts:
            return root
    except (OSError, GuardError, subprocess.SubprocessError):
        pass
    return None


def vm_mount(vm, data_root, deadline):
    try:
        output = run_local([*vm, "findmnt", "--json", "--target", data_root,
                            "--output", "TARGET,FSTYPE,VFS-OPTIONS,FS-OPTIONS"], deadline)
        mount, = json.loads(output)["filesystems"]
        target = mount["target"]
        vfs = set(mount["vfs-options"].split(","))
        options = vfs | set(mount["fs-options"].split(","))
        if re.fullmatch(r"/[a-zA-Z0-9._/-]*", target) and ".." not in Path(target).parts:
            read_only = bool(options & {"ro", "emergency_ro"})
            return target, read_only, not read_only and "rw" in vfs and mount["fstype"] == "ext4"
    except (OSError, GuardError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def container_mount(vm, root, engine, deadline):
    if root:
        return vm_mount(vm, root, deadline)
    if engine == "docker":
        return vm_mount(vm, "/var/lib/docker", deadline) or vm_mount(vm, "/var/lib", deadline)
    return None


def read_only_vm(restart):
    if restart:
        return f"Container VM disk is read-only. Free host space, then restart {restart}."
    return "Container storage is read-only. Free host space and check the container engine's data filesystem."


def container_disk_usage(cli, deadline):
    try:
        return run_container([*cli, "system", "df"], deadline).rstrip()
    except (OSError, GuardError, subprocess.SubprocessError):
        return ""


def kiri_storage(cli, operation, deadline, *, limit=8):
    kiri = shutil.which("kiri") or Path.home() / ".kiri/bin/kiri"
    return run_container([kiri, "storage", operation], deadline, limit=limit,
                         env=dict(os.environ, KIRI_SOCKET=cli[-1].removeprefix("unix://"))).rstrip()


def container_status(runtime, engine, deadline):
    cli, vm, restart = runtime
    host_usage = ""
    if restart == "Kiri":
        try:
            output = kiri_storage(cli, "status", deadline)
            if output:
                host_usage = f"Kiri storage usage:\n{output}"
        except ReadOnlyContainerStore:
            return read_only_vm(restart)
        except (OSError, GuardError, subprocess.SubprocessError):
            pass
    if vm:
        try:
            root = container_data_root(cli, engine, deadline)
        except ReadOnlyContainerStore:
            return read_only_vm(restart)
        mount = container_mount(vm, root, engine, deadline)
        if mount:
            target, read_only, _ = mount
            state = read_only_vm(restart) if read_only else "Container VM data mount is writable."
            try:
                output = run_local([*vm, "df", "-Pk", "--", target], deadline)
                _, size, used, _, percent, *_ = output.splitlines()[-1].split()
                return f"Container VM disk uses {int(used) / 1024**2:.1f} of {int(size) / 1024**2:.1f} GiB ({percent}). {state}"
            except (OSError, GuardError, subprocess.SubprocessError, ValueError, IndexError):
                return state
    try:
        output = container_disk_usage(cli, deadline)
        usage = f"{restart or engine.capitalize()} engine usage (VM mount state unavailable):\n{output}" if output else ""
    except ReadOnlyContainerStore:
        usage = read_only_vm(restart)
    if usage and restart in DESKTOP_DISKS:
        try:
            disk = (Path.home() / DESKTOP_DISKS[restart]).stat()
            if stat.S_ISREG(disk.st_mode):
                host_usage = f"{restart} VM disk occupies {disk.st_blocks * 512 / GIB:.1f} GiB on macOS."
        except OSError:
            pass
    return "\n".join(filter(None, (host_usage, usage)))


def stale_test_images(cli, deadline):
    output = run_container([*cli, "images", "--format", "{{.Repository}}:{{.Tag}}\t{{.CreatedSince}}"], deadline)
    images = []
    for line in output.splitlines():
        name, separator, created = line.partition("\t")
        if not separator or not TEST_IMAGE_PATTERN.match(name):
            continue
        if re.search(r"\b(?:seconds?|minutes?|hours?)\s+ago\b", created, re.IGNORECASE):
            continue
        images.append(name)
    return images


def clean_containers(workspace, target, settings, deadline):
    engine = settings.get("runtime", "docker")
    runtime = local_container_runtime(engine, deadline)
    if not runtime:
        return []
    try:
        check_active_work(engine, deadline)
    except GuardError as error:
        return [f"Skipped containers ({engine}): {error}"]
    cli, vm, restart = runtime
    try:
        root = container_data_root(cli, engine, deadline)
        if root and restart and not vm:
            container_disk_usage(cli, deadline)
    except ReadOnlyContainerStore:
        return [read_only_vm(restart)]
    if vm:
        mount = container_mount(vm, root, engine, deadline)
        if mount and mount[1]:
            return [read_only_vm(restart)]
        if root and not mount:
            return [f"Could not verify the {restart} container data mount. Container cleanup skipped."]
    if not root:
        return []

    prunes = []
    if settings.get("prune_stopped"):
        prunes.append(("container", "prune", "-f", "--filter", "until=24h"))
    failures = []
    if settings.get("prune_test_images") and free_bytes(workspace) < target and time.monotonic() < deadline:
        try:
            images = stale_test_images(cli, deadline)
            if images:
                run_container([*cli, "image", "rm", *images], deadline, limit=30)
        except ReadOnlyContainerStore:
            return [read_only_vm(restart)]
        except (OSError, GuardError, subprocess.SubprocessError):
            failures.append(f"{engine.capitalize()} stale test-image prune failed.")
    prunes.append(("image", "prune", "-f"))
    if engine == "docker":
        prunes.append(("builder", "prune", "-f"))
    for command in prunes:
        if free_bytes(workspace) >= target or time.monotonic() >= deadline:
            return failures
        try:
            run_container([*cli, *command], deadline, limit=30)
        except ReadOnlyContainerStore:
            return [*failures, read_only_vm(restart)]
        except (OSError, GuardError, subprocess.SubprocessError):
            failures.append(f"{engine.capitalize()} {command[0]} prune failed.")
    if vm and free_bytes(workspace) < target:
        current = vm_mount(vm, root, deadline)
        if current and current[1]:
            failures.append(read_only_vm(restart))
        elif current and current == mount and current[2]:
            try:
                run_container([*vm, "sudo", "-n", "fstrim", "-v", "--", current[0]], deadline, limit=30)
            except ReadOnlyContainerStore:
                failures.append(read_only_vm(restart))
            except (OSError, GuardError, subprocess.SubprocessError):
                failures.append(f"{restart} could not trim its container data mount.")
    elif restart == "Kiri" and free_bytes(workspace) < target and time.monotonic() < deadline:
        try:
            kiri_storage(cli, "reclaim", deadline, limit=30)
        except ReadOnlyContainerStore:
            failures.append(read_only_vm(restart))
        except (OSError, GuardError, subprocess.SubprocessError):
            failures.append("Kiri could not reclaim VM disk space.")
    return failures


def preview_containers(settings, deadline):
    engine = settings.get("runtime", "docker")
    runtime = local_container_runtime(engine, deadline)
    if not runtime:
        return f"Skipped containers ({engine}): no active local runtime."
    try:
        check_active_work(engine, deadline)
    except GuardError as error:
        return f"Skipped containers ({engine}): {error}"
    cli, vm, restart = runtime
    label = restart or engine.capitalize()
    try:
        root = container_data_root(cli, engine, deadline)
        if root and restart and not vm:
            container_disk_usage(cli, deadline)
    except ReadOnlyContainerStore:
        return f"Skipped containers ({label}): {read_only_vm(restart)}"
    mount = None
    if vm:
        mount = container_mount(vm, root, engine, deadline)
        if mount and mount[1]:
            return f"Skipped containers ({label}): {read_only_vm(restart)}"
        if root and not mount:
            return f"Skipped containers ({label}): could not verify container data mount."
    if not root:
        return f"Skipped containers ({label}): container data root unavailable."
    steps = []
    if settings.get("prune_stopped"):
        steps.append("stopped containers >24h")
    if settings.get("prune_test_images"):
        steps.append("stale test images >24h")
    steps.append("dangling images")
    if engine == "docker":
        steps.append("build cache")
    if mount and mount[2]:
        steps.append("VM ext4 trim")
    elif restart == "Kiri":
        steps.append("Kiri storage reclaim")
    return f"Would clean {label} container resources ({', '.join(steps)})."


def inspect_git_worktree(worktree, deadline, cwd_snapshot=None, *, force_idle_days=None):
    if worktree.is_symlink() or (worktree.exists() and worktree.resolve() != worktree):
        return None, "contains a symlink", False
    if not worktree.is_dir():
        return None, "does not exist", False
    if worktree.stat().st_uid != os.getuid():
        return None, "not owned by current user", False
    if shutil.which("git") is None:
        return None, "git is unavailable", False
    try:
        git_dir = Path(run_local(["git", "-C", str(worktree), "rev-parse", "--git-dir"], deadline).strip())
        common_dir = Path(run_local(["git", "-C", str(worktree), "rev-parse", "--git-common-dir"], deadline).strip())
    except (GuardError, OSError, subprocess.SubprocessError):
        return None, "not a valid Git worktree", False
    if not git_dir.is_absolute():
        git_dir = (worktree / git_dir).resolve()
    else:
        git_dir = git_dir.resolve()
    if not common_dir.is_absolute():
        common_dir = (worktree / common_dir).resolve()
    else:
        common_dir = common_dir.resolve()
    if git_dir == common_dir:
        return None, "primary Git checkout is protected", False
    main_repo = common_dir.parent
    porcelain = run_local(["git", "-C", str(main_repo), "worktree", "list", "--porcelain"], deadline)
    current_path = None
    for line in porcelain.splitlines():
        if line.startswith("worktree "):
            current_path = Path(line.removeprefix("worktree ")).resolve()
        elif line.startswith("locked") and current_path == worktree.resolve():
            return None, "worktree is locked", False
    branch = subprocess.run(["git", "-C", str(worktree), "symbolic-ref", "-q", "HEAD"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=min(5, max(0.1, deadline - time.monotonic())))
    if branch.returncode != 0:
        refs = run_local(["git", "-C", str(worktree), "for-each-ref", "--points-at=HEAD",
                          "refs/heads", "refs/tags"], deadline)
        if not refs.strip():
            return None, "detached HEAD has no branch or tag", False
    if cwd_snapshot is None:
        cwd_snapshot = lsof_cwd_snapshot(deadline)
    if isinstance(cwd_snapshot, Exception):
        raise GuardError("Could not check for processes working in this Git worktree.") from cwd_snapshot
    for field in cwd_snapshot.split(b"\0"):
        field = field.lstrip(b"\n")
        if field.startswith(b"n/") and Path(os.fsdecode(field[1:])).is_relative_to(worktree):
            return None, "a process is working in this worktree", False
    status = run_local(["git", "-C", str(worktree), "status", "--porcelain", "--ignored"], deadline)
    dirty = bool(status.strip())
    if dirty and force_idle_days is None:
        return None, "contains local changes, untracked files, or ignored files", False
    idle_minutes = (force_idle_days * 1440) if dirty else 1440
    recent = subprocess.check_output(
        ["find", "-P", str(worktree), "-xdev", "-mmin", f"-{idle_minutes}", "-print", "-quit"],
        timeout=max(0.1, deadline - time.monotonic()),
    )
    if recent:
        detail = f"modified in the past {force_idle_days} days" if dirty else "modified in the past 24 hours"
        return None, detail, False
    return main_repo, None, dirty


def clean_git_worktree(worktree, deadline, cwd_snapshot=None, *, force_idle_days=None):
    main_repo, reason, needs_force = inspect_git_worktree(
        worktree, deadline, cwd_snapshot, force_idle_days=force_idle_days
    )
    if main_repo is None:
        return False, reason
    command = ["git", "-C", str(main_repo), "worktree", "remove"]
    if needs_force:
        command.append("--force")
    command.append(str(worktree))
    run_local(command, deadline, limit=30)
    return True, None


def preview_recovery(workspace, before, minimum, target, projects, cargo, generated, settings, filesystem,
                     deadline, *, force=False):
    if before < minimum:
        state = "Normal cleanup would start."
        relation = f"is below the {minimum // GIB} GiB minimum"
    elif force:
        state = "Forced cleanup would process all eligible workspace outputs."
        relation = f"meets the {minimum // GIB} GiB minimum"
    else:
        state = "Normal cleanup would skip; pass force to clean eligible workspace outputs."
        relation = f"meets the {minimum // GIB} GiB minimum"
    header = f"Dry run (no files deleted): {before / GIB:.1f} GiB free {relation} (target {target // GIB} GiB). {state}"
    items = []
    reclaimable = 0

    for relative in projects:
        project = workspace / relative
        if time.monotonic() >= deadline:
            items.append("- Cleanup preview reached its time limit.")
            break
        try:
            if not eligible(project, filesystem):
                _, reason = inspect_cargo(project, filesystem)
                items.append(f"- Skipped {relative}: {reason or 'ineligible'}.")
                continue
            executable = str(cargo) if cargo else shutil.which("cargo")
            if executable is None or not os.access(executable, os.X_OK):
                items.append("- Cargo is unavailable. Set its executable path in the guard config.")
                break
            if cargo_busy():
                items.append("- A Cargo or Rust compiler process is running. Retry when it finishes.")
                break
            size = directory_bytes(project / "target/debug", deadline)
            detail = f" ({format_bytes(size)})" if size is not None else ""
            if size is not None:
                reclaimable += size
            items.append(f"- Would clean {relative}/target/debug{detail}.")
        except (GuardError, OSError, subprocess.SubprocessError) as error:
            details = getattr(error, "stderr", None) or str(error)
            items.append(f"- Skipped {relative}: {details.strip()[-400:]}")

    cwd_snapshot = None
    if generated:
        try:
            cwd_snapshot = lsof_cwd_snapshot(deadline)
        except (OSError, subprocess.SubprocessError) as error:
            cwd_snapshot = error

    def preview_generated(relative):
        if time.monotonic() >= deadline:
            return relative, None, "Cleanup preview reached its time limit."
        try:
            find, reason = check_generated(workspace / relative, filesystem, deadline, cwd_snapshot)
            if find is None:
                return relative, None, f"Skipped {relative}: {reason}."
            size = directory_bytes(workspace / relative, deadline)
            return relative, size, None
        except (GuardError, OSError, subprocess.SubprocessError) as error:
            details = getattr(error, "stderr", None) or str(error)
            return relative, None, f"Skipped {relative}: {details.strip()[-400:]}"

    if generated:
        with ThreadPoolExecutor(max_workers=min(6, len(generated))) as executor:
            preview_results = list(executor.map(preview_generated, generated))
        for relative, size, result in preview_results:
            if time.monotonic() >= deadline and result is None:
                items.append("- Cleanup preview reached its time limit.")
                break
            if result is not None:
                items.append(f"- {result}")
                continue
            detail = f" ({format_bytes(size)})" if size is not None else ""
            if size is not None:
                reclaimable += size
            items.append(f"- Would clean {relative}{detail}.")

    worktree_cfg = settings.get("worktree_cleanup", {})
    if worktree_cfg.get("enabled"):
        worktrees = discover_worktrees(workspace, worktree_cfg.get("roots", ()))
        if before >= target:
            items.append(f"- Skipped worktrees: free space meets the {target // GIB} GiB target.")
        elif worktrees:
            if cwd_snapshot is None:
                try:
                    cwd_snapshot = lsof_cwd_snapshot(deadline)
                except (OSError, subprocess.SubprocessError) as error:
                    cwd_snapshot = error
            for worktree in worktrees:
                if time.monotonic() >= deadline:
                    items.append("- Cleanup preview reached its time limit.")
                    break
                try:
                    main_repo, reason, needs_force = inspect_git_worktree(
                        worktree, deadline, cwd_snapshot, force_idle_days=worktree_cfg.get("force_idle_days")
                    )
                    if main_repo is None:
                        items.append(f"- Skipped worktree {worktree}: {reason}.")
                    else:
                        size = directory_bytes(worktree, deadline)
                        detail = f" ({format_bytes(size)})" if size is not None else ""
                        mode = " (force)" if needs_force else ""
                        items.append(f"- Would remove worktree{mode} {worktree}{detail}.")
                except (GuardError, OSError, subprocess.SubprocessError) as error:
                    details = getattr(error, "stderr", None) or str(error)
                    items.append(f"- Skipped worktree {worktree}: {details.strip()[-400:]}")

    caches = list(dict.fromkeys(settings.get("cache_cleanup", [])))
    if caches:
        if before >= target:
            items.append(f"- Skipped caches ({', '.join(caches)}): free space meets the {target // GIB} GiB target.")
        else:
            try:
                ps_snapshot = ps_command_snapshot(deadline)
            except (GuardError, OSError, subprocess.SubprocessError) as error:
                ps_snapshot = error
            with ThreadPoolExecutor(max_workers=min(6, len(caches))) as executor:
                cache_results = list(executor.map(
                    lambda name: preview_cache(name, filesystem, deadline, ps_snapshot=ps_snapshot),
                    caches,
                ))
            for result in cache_results:
                if time.monotonic() >= deadline:
                    items.append("- Cleanup preview reached its time limit.")
                    break
                items.append(f"- {result}")

    containers = settings.get("containers", {})
    if containers.get("enabled"):
        engine = containers.get("runtime", "docker")
        if before >= target:
            items.append(f"- Skipped containers ({engine}): free space meets the {target // GIB} GiB target.")
        elif time.monotonic() < deadline:
            items.append(f"- {preview_containers(containers, deadline)}")

    lines = [header]
    if projects or generated:
        lines.append(f"Estimated eligible workspace output: {format_bytes(reclaimable)}.")
    lines.extend(items or ["- No cleanup targets are configured."])
    return "\n".join(lines)


def recover(path, workspace, minimum, target, projects, cargo, background, generated=(), *,
            force=False, dry_run=False, data=None):
    if background and not dry_run and free_bytes(workspace) >= minimum:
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
        filesystem = workspace.stat().st_dev
        settings = data or {}
        if dry_run:
            return preview_recovery(workspace, before, minimum, target, projects, cargo, generated, settings,
                                    filesystem, deadline, force=force)
        if not force and before >= minimum:
            return ""
        actions = []
        notes = []
        for relative in projects:
            project = workspace / relative
            if not force and free_bytes(workspace) >= target:
                break
            if time.monotonic() >= deadline:
                notes.append("Cleanup reached its time limit. Retry to continue.")
                break
            try:
                if not eligible(project, filesystem):
                    _, reason = inspect_cargo(project, filesystem)
                    if reason and reason != "target/debug does not exist":
                        notes.append(f"Skipped {relative}: {reason}.")
                    continue
                executable = str(cargo) if cargo else shutil.which("cargo")
                if executable is None or not os.access(executable, os.X_OK):
                    notes.append("Cargo is unavailable. Set its executable path in the guard config.")
                    break
                cargo_env = dict(os.environ, PATH=os.pathsep.join([
                    str(Path(executable).parent), *os.get_exec_path()
                ]))
                # shortcut: external builds can start after pgrep, coordinate builds if this becomes frequent.
                if cargo_busy():
                    notes.append("A Cargo or Rust compiler process is running. Retry when it finishes.")
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    notes.append("Cleanup reached its time limit. Retry to continue.")
                    break
                step_before = free_bytes(workspace)
                subprocess.run(
                    [executable, "clean", "--frozen", "--profile", "dev",
                     "--target-dir", str(project / "target"), "--config",
                     f"build.build-dir={json.dumps(str(project / 'target'), ensure_ascii=False)}"],
                    cwd=project, env=cargo_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    check=True, text=True, timeout=remaining,
                )
                actions.append(f"Cleaned {relative}/target/debug{reclaimed_suffix(step_before, free_bytes(workspace))}.")
            except subprocess.CalledProcessError as error:
                details = (error.stderr or str(error)).strip()[-400:]
                notes.append(f"{relative}: {details}")
            except (OSError, subprocess.SubprocessError) as error:
                notes.append(f"{relative}: {error}")

        for relative in generated:
            if not force and free_bytes(workspace) >= target:
                break
            if time.monotonic() >= deadline:
                notes.append("Cleanup reached its time limit. Retry to continue.")
                break
            try:
                step_before = free_bytes(workspace)
                directory = workspace / relative
                measured = directory_bytes(directory, deadline)
                if clean_generated(directory, filesystem, deadline):
                    step_after = free_bytes(workspace)
                    actions.append(f"Cleaned {relative}{measured_suffix(measured, step_before, step_after)}.")
                else:
                    _, reason = inspect_worktree(workspace / relative, filesystem)
                    if reason and reason != "does not exist":
                        notes.append(f"Skipped {relative}: {reason}.")
            except subprocess.CalledProcessError as error:
                details = (error.stderr or str(error)).strip()[-400:]
                notes.append(f"{relative}: {details}")
            except GuardError as error:
                notes.append(f"Skipped {relative}: {error}")
            except (OSError, subprocess.SubprocessError) as error:
                notes.append(f"{relative}: {error}")

        worktree_cfg = settings.get("worktree_cleanup", {})
        if worktree_cfg.get("enabled"):
            for worktree in discover_worktrees(workspace, worktree_cfg.get("roots", ())):
                if free_bytes(workspace) >= target or time.monotonic() >= deadline:
                    break
                try:
                    step_before = free_bytes(workspace)
                    measured = directory_bytes(worktree, deadline)
                    cleaned, reason = clean_git_worktree(
                        worktree, deadline, force_idle_days=worktree_cfg.get("force_idle_days")
                    )
                    if cleaned:
                        step_after = free_bytes(workspace)
                        actions.append(f"Removed worktree {worktree}{measured_suffix(measured, step_before, step_after)}.")
                    elif reason:
                        notes.append(f"Skipped worktree {worktree}: {reason}.")
                except (GuardError, OSError, subprocess.SubprocessError) as error:
                    details = getattr(error, "stderr", None) or str(error)
                    notes.append(f"Skipped worktree {worktree}: {details.strip()[-400:]}")

        for name in dict.fromkeys(settings.get("cache_cleanup", [])):
            if free_bytes(workspace) >= target or time.monotonic() >= deadline:
                break
            try:
                step_before = free_bytes(workspace)
                if clean_cache(name, filesystem, deadline) is not False:
                    actions.append(f"Cleaned cache {name}{reclaimed_suffix(step_before, free_bytes(workspace))}.")
            except (GuardError, OSError, subprocess.SubprocessError) as error:
                details = getattr(error, "stderr", None) or str(error)
                notes.append(f"{name}: {format_cache_error(name, details)}")
        containers = settings.get("containers", {})
        if containers.get("enabled") and free_bytes(workspace) < target and time.monotonic() < deadline:
            step_before = free_bytes(workspace)
            container_failures = clean_containers(workspace, target, containers, deadline)
            step_after = free_bytes(workspace)
            if step_after > step_before:
                actions.append(f"Cleaned container resources (+{format_bytes(step_after - step_before)}).")
            notes.extend(container_failures)

        after = free_bytes(workspace)
        if after < minimum:
            details = " ".join([*actions, *notes]) or "Run storage_guard.py scan to review workspace usage."
            raise GuardError(
                f"{after / GIB:.1f} GiB free, below the {minimum // GIB} GiB minimum. {details}"
            )
        summary = f"Free space was {before / GIB:.1f} GiB before cleanup and {after / GIB:.1f} GiB afterward."
        details = [f"- {entry}" for entry in (*actions, *notes)]
        if not details:
            details = ["- No configured outputs needed cleanup."]
        return "\n".join([summary, *details])


def reply(mode, client, error, message, *, json_output=False, json_data=None):
    if json_output:
        payload = dict(json_data or {})
        payload["mode"] = mode
        payload["error"] = error
        payload["message"] = message
        print(json.dumps(payload))
        return 2 if error else 0
    if mode == "hook":
        if error and client == "copilot":
            print(json.dumps({"permissionDecision": "deny", "permissionDecisionReason": message}))
            return 0
        if error and client == "antigravity":
            print(json.dumps({"decision": "deny", "reason": message}))
            return 0
        if error:
            print(message, file=sys.stderr)
            return 2
        if client == "antigravity":
            print("{}")
        return 0
    if message:
        print(message, file=sys.stderr if error else sys.stdout)
    return 2 if error else 0


def status_summary(free, minimum, target):
    return (f"{free / GIB:.1f} GiB free. "
            f"Cleanup starts below {minimum // GIB} GiB and aims for {target // GIB} GiB.")


def hook_context(client, event, message):
    if not message:
        if client == "antigravity":
            print("{}")
        return
    if client in ("claude", "codex"):
        payload = {"hookEventName": "SessionStart" if event == "session-start" else "PreToolUse",
                   "additionalContext": message}
        print(json.dumps({"hookSpecificOutput": payload}))
    elif client == "copilot" and event in ("session-start", "post-tool"):
        print(json.dumps({"additionalContext": message}))
    elif client == "hermes" and event == "model":
        print(json.dumps({"context": message}))
    elif client == "antigravity" and event in ("session-start", "model"):
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": message}}]}))
    elif client == "antigravity":
        print("{}")
    else:
        print(message, file=sys.stderr)


def save_hook_result(path, client, result):
    if not client or not result:
        return
    fd = os.open(path.with_name(f"hook-result-{client}.lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        file.seek(0)
        file.write(result.encode("utf-8")[:8192])
        file.flush()
        file.truncate()


def take_hook_result(path, client, event):
    supported = ((client in ("claude", "codex") and event in ("tool", "session-start"))
                 or (client == "copilot" and event in ("session-start", "post-tool"))
                 or (client == "hermes" and event == "model")
                 or (client == "antigravity" and event in ("session-start", "model")))
    if not supported:
        return ""
    with due(path.with_name(f"hook-result-{client}.lock"), 0) as fd:
        if fd is None:
            return ""
        info = os.fstat(fd)
        if not info.st_size:
            return ""
        message = os.pread(fd, 8192, 0).decode("utf-8", errors="replace")
        os.ftruncate(fd, 0)
        return message if 0 <= time.time() - info.st_mtime < 3600 else ""


def advisory_hook(path, workspace, minimum, target, data, event, client):
    first_status = event == "session-start"
    try:
        result = take_hook_result(path, client, event)
    except OSError as error:
        print(f"Workspace storage guard hook result: {error}", file=sys.stderr)
        result = ""
    if result:
        result = f"Storage recovery: {result}"
        if result.startswith("Storage recovery: Cleanup failed:"):
            result += ("\nReport unresolved low space and continue work that needs little disk space. "
                       "Retry normal recovery when the reported conditions change; "
                       "do not force cleanup without an explicit user request.")
    check_file = f"hook-{event}.lock"
    with due(path.with_name(check_file), 0 if first_status else HOOK_CHECK_INTERVAL) as fd:
        if fd is None:
            hook_context(client, event, result)
            return
        free = free_bytes(workspace)
        disk = status_summary(free, minimum, target) if first_status else ""
        if free < minimum:
            disk = f"Disk space is low ({free / GIB:.1f} GiB free)."
            with due(path.with_name("cleanup-request.lock"), HOOK_CHECK_INTERVAL) as request:
                if request is not None:
                    try:
                        subprocess.Popen(
                            [sys.executable, str(Path(__file__).resolve()), "--config", str(path), "background",
                             "--hook-client", client],
                            cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True,
                        )
                        os.pwrite(request, b"\n", 0)
                        disk += " Automatic recovery was requested in the background."
                    except OSError as error:
                        print(f"Workspace storage guard: {error}", file=sys.stderr)
                        disk += " Could not request automatic recovery; use restore_storage without force if available."
                else:
                    disk += " Automatic recovery was recently requested; it may still be running."
            disk += (" Continue work that needs little disk space; check storage_status before large downloads, "
                     "builds, or installs and resume them when space is sufficient.")
        memory = memory_message(data.get("max_mem_used_pct"), status=first_status)
        hook_context(client, event, "\n".join(filter(None, (disk, memory, result))))
        os.pwrite(fd, b"\n", 0)


def storage_tool_call(client):
    if sys.stdin.isatty():
        return False
    try:
        event = json.load(sys.stdin)
    except (ValueError, OSError, RecursionError):
        return False
    if not isinstance(event, dict):
        return False
    if client == "antigravity":
        call = event.get("toolCall")
        if not isinstance(call, dict):
            return False
        name = call.get("name")
        args = call.get("args")
        if name == "call_mcp_tool" and isinstance(args, dict):
            return args.get("ServerName") == MCP_SERVER and args.get("ToolName") in MCP_TOOLS
        if not isinstance(name, str):
            return False
        server, _, tool = name.rpartition("__")
        return tool in MCP_TOOLS and server in (f"mcp__{MCP_SERVER}", f"mcp__{MCP_SERVER.replace('-', '_')}")
    key = "toolName" if client == "copilot" else "tool_name"
    name = event.get(key)
    if not isinstance(name, str):
        return False
    if client == "copilot":
        server, _, tool = name.rpartition("-")
        return server == MCP_SERVER and tool in MCP_TOOLS
    server, _, tool = name.rpartition("__")
    return tool in MCP_TOOLS and server in (f"mcp__{MCP_SERVER}", f"mcp__{MCP_SERVER.replace('-', '_')}")


def scan_depth(value):
    try:
        depth = int(value)
        if depth >= 0:
            return depth
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("depth must be a non-negative integer")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--json", action="store_true", help="emit structured JSON output")
    commands = parser.add_subparsers(dest="mode", required=True)
    for mode in ("status", "test-notification", "scan-caches", "suggest"):
        commands.add_parser(mode)
    background_command = commands.add_parser("background")
    background_command.add_argument("--hook-client", choices=("claude", "codex", "copilot", "hermes", "antigravity"),
                                    help=argparse.SUPPRESS)
    scan_command = commands.add_parser("scan")
    scan_command.add_argument("--depth", type=scan_depth, default=2,
                              help="maximum directory depth to report (default: 2)")
    manual = commands.add_parser("guard")
    manual.add_argument("--force", action="store_true", help="clean all eligible paths regardless of free space")
    manual.add_argument("--dry-run", action="store_true",
                        help="preview eligible cleanup actions and skip reasons without deleting files")
    hook = commands.add_parser("hook")
    hook.add_argument("client", choices=("claude", "codex", "copilot", "hermes", "antigravity"))
    hook.add_argument("--event", choices=("tool", "session-start", "post-tool", "model"), default="tool")
    args = parser.parse_args()
    client = getattr(args, "client", None)
    if args.mode == "hook" and args.event == "tool" and storage_tool_call(client):
        if client == "antigravity":
            print("{}")
        return 0
    path = args.config.expanduser().absolute()
    enforce = False
    json_data = {}
    try:
        workspace, minimum, target, projects, cargo, generated, data = read_config(path)
        json_data = {
            "workspace": str(workspace),
            "free_bytes": free_bytes(workspace),
            "min_free_bytes": minimum,
            "target_free_bytes": target,
        }
        if args.mode == "status":
            containers = ""
            settings = data.get("containers", {})
            if settings.get("enabled"):
                deadline = time.monotonic() + 20
                engine = settings.get("runtime", "docker")
                runtime = local_container_runtime(engine, deadline)
                if runtime:
                    containers = container_status(runtime, engine, deadline)
            message = "\n".join(filter(None, (
                status_summary(free_bytes(workspace), minimum, target),
                memory_message(data.get("max_mem_used_pct"), status=True),
                containers,
            )))
        elif args.mode == "test-notification":
            if not data.get("notify", False):
                raise GuardError('Enable "notify" in the config before testing notifications.')
            if sys.platform != "darwin" and not sys.platform.startswith("linux"):
                raise GuardError("Desktop notifications are supported only on macOS and Linux.")
            notify_cleanup(path, workspace, minimum, data, "This is a test notification.", manual=True)
            message = "Test notification submitted. Check your desktop notification settings if it does not appear."
        elif args.mode == "scan":
            message = (
                f"{free_bytes(workspace) / GIB:.1f} GiB free on the workspace volume.\n"
                f"{scan(workspace, args.depth)}"
            )
        elif args.mode == "scan-caches":
            message = scan_caches(time.monotonic() + 180)
        elif args.mode == "suggest":
            message = suggest_config(workspace, projects, generated, time.monotonic() + 30)
        elif args.mode == "hook" and (args.event != "tool" or data.get("hook_mode") != "enforce"):
            advisory_hook(path, workspace, minimum, target, data, args.event, client)
            return 0
        else:
            enforce = args.mode == "hook"
            background = args.mode == "background"
            notify = background or enforce or (args.mode == "guard" and not args.dry_run)
            result = ""
            try:
                message = recover(path, workspace, minimum, target, projects, cargo, background, generated,
                                  force=getattr(args, "force", False),
                                  dry_run=getattr(args, "dry_run", False), data=data)
                result = message or ("No cleanup needed." if args.mode == "guard" else "")
            except (GuardError, KeyError, OSError, RecursionError, TypeError, ValueError,
                    subprocess.SubprocessError) as err:
                result = f"Cleanup failed: {err}"
                raise
            finally:
                if background and result:
                    try:
                        save_hook_result(path, args.hook_client, result)
                    except (OSError, UnicodeError) as err:
                        print(f"Workspace storage guard hook result: {err}", file=sys.stderr)
                if notify and (not enforce or result):
                    try:
                        notify_cleanup(path, workspace, minimum, data, result, manual=args.mode == "guard")
                    except (OSError, subprocess.SubprocessError) as err:
                        print(f"Workspace storage guard notification: {err}", file=sys.stderr)
    except (GuardError, KeyError, OSError, RecursionError, TypeError, ValueError, subprocess.SubprocessError) as err:
        if args.mode == "hook" and not enforce:
            print(f"Workspace storage guard: {err}", file=sys.stderr)
            if client == "antigravity":
                print("{}")
            return 0
        return reply(args.mode, client, True, f"Workspace storage guard: {err}",
                     json_output=args.json, json_data=json_data)
    if args.mode in ("guard", "background"):
        json_data["free_bytes"] = free_bytes(workspace)
    return reply(args.mode, client, False, message, json_output=args.json, json_data=json_data)


if __name__ == "__main__":
    sys.exit(main())
