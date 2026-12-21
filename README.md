# Workspace Storage Guard

<p align="center">
  <img src="docs/images/workspace-storage-guard-comic.jpg" alt="Workspace Storage Guard comic: The Zero-Byte Avenger" width="600">
</p>

**Stop losing builds, Docker VMs, and AI coding sessions to "No space left on device."**

Workspace Storage Guard is a local MCP server, CLI, and agent-hook guard for macOS and Linux that watches your disk, finds what is silently eating your SSD, and safely reclaims **10–50+ GiB** of rebuildable artifacts—**without interrupting active builds, dirty Git work, or running containers.**

- **Built for AI-assisted coding:** Works out of the box with **Claude Code**, **Codex**, **GitHub Copilot CLI**, **Hermes Agent**, and **Antigravity (`agy`)** over MCP and lifecycle hooks.
- **Zero-guesswork safety:** Checks `git`, `lsof`, `pgrep`, symlinks, filesystem boundaries, and 24-hour idle windows before touching a single file—and lets you preview every decision with `--dry-run`.
- **Clears what actually piles up:** Reclaims Cargo `target/debug`, `node_modules`, `.next`, `.build`, Go build/module caches, `uv`/`pip`/`npm`/`pnpm`/Homebrew/Playwright/linter caches, Codex & Claude desktop caches, stale AI Git worktrees, Xcode `DerivedData`/simulators/unused runtimes, and Docker/Podman/Kiri/Rancher/Colima bloat.

## Why developers use it

| Pain point | How Workspace Storage Guard solves it |
| :--- | :--- |
| **"My SSD is full again and I don't know why"** | `scan_storage` ranks your biggest folders, surfaces nested Git repos with ignored build bloat, and lists stale AI worktrees. `scan_caches` audits 15+ developer & AI caches in one shot. |
| **"Cleaners broke my running build or deleted uncommitted work"** | Every cleaner checks active processes (`cargo`, `go`, `uv`, `npm`, `pnpm`, `playwright`, `docker`, `Xcode`, `Codex`, `Claude`), `lsof` open working directories, and Git tracked/dirty state. |
| **"My coding agent keeps downloading until disk hits 0 B"** | Advisory and enforcing hooks warn your agent early, trigger detached background cleanup below `min_free_gib`, and stop cleanly once `target_free_gib` is reached. |
| **"Docker / Rancher / Colima / Kiri never gives disk back"** | Prunes dangling images, build cache, stale test images, and old stopped containers—then runs VM `fstrim` or `kiri storage reclaim` to return space to macOS. |

## How it works

```mermaid
flowchart LR
    A[Agent via MCP,<br/>CLI, or Hook] --> B[Scan workspace,<br/>repos, worktrees & caches]
    A --> C[Request cleanup]
    D[Agent Hooks or<br/>macOS LaunchAgent] --> C
    C --> E{Free space below<br/>min_free_gib?}
    E -- Yes --> F[Clean eligible Cargo &<br/>disposable paths]
    F --> G[Optionally clean worktrees,<br/>caches & containers]
    G --> H[Stop at target_free_gib]
    E -- No --> I[All clear — nothing deleted]
```

The minimum (`min_free_gib`) triggers normal cleanup, and the target (`target_free_gib`) stops it as soon as enough space is recovered. Use `--dry-run` to preview every action and skip reason, or `--force` to clean all eligible workspace outputs regardless of free space. [See the cleanup flow](docs/usage.md#how-cleanup-works)

## 30-second quick start

Install `uv`, create your local config, and register the MCP server in **Codex**, **Claude Code**, **GitHub Copilot CLI**, **Hermes Agent**, or **Antigravity (`agy`)**. [Full setup guide](docs/setup.md)

```sh
codex mcp add workspace-storage-guard -- "$(command -v uvx)" \
	--default-index https://pypi.org/simple workspace-storage-guard@0.5.15
```

Start a fresh agent session and ask:
> *"Call `storage_status` and `scan_caches` on `workspace-storage-guard`."*

For terminal commands (`storage-guard status`, `storage-guard scan`, `storage-guard suggest`), agent hooks, or the 5-minute macOS LaunchAgent, install the persistent CLI:

```sh
uv tool install --default-index https://pypi.org/simple 'workspace-storage-guard==0.5.15'
storage-guard suggest   # auto-discover cargo_projects & disposable_paths for your config
```

[Install the CLI & connect hooks](docs/setup.md#install-the-cli-with-uv)

## What your agent & CLI can do

- **`storage_status` / `status`**: Free space, cleanup thresholds, optional memory/top-5 process warnings, and Docker/Podman/Kiri VM disk usage.
- **`scan_storage` / `scan`**: Top 20 largest directories (configurable `--depth`), nested Git repos with ignored build output, and stale AI worktrees (`$CODEX_HOME/worktrees`, `.claude/worktrees`).
- **`scan_caches` / `scan-caches`**: Instant audit of Go (`go-build`, `go-modules`), Node (`npm`, `pnpm-store`), Python (`uv`, `pip`), Rust (`cargo-registry`, `cargo-git`), Homebrew, Playwright, `golangci-lint`, `goimports`, Codex/Claude storage & desktop caches, and Xcode `DerivedData`, simulator caches, and removable simulator runtimes.
- **`restore_storage` / `guard`**: Safe, lock-protected cleanup across workspace allowlists, stale Git worktrees, opt-in developer caches, and container runtimes—with `{"dry_run": true}` preview and `{"force": true}` override.
- **`storage-guard suggest`**: Scans your workspace for Cargo projects and Git-ignored build directories (`.next`, `node_modules`, `.build`, `.venv`) and prints ready-to-paste config entries.

Your workspace path and allowlists live in a per-user local config. Scan results include local paths and may be shared with your agent’s model provider. [Usage guide](docs/usage.md)

## Automate & stay protected

Run Storage Guard from the terminal, attach advisory or enforcing hooks to your AI coding agents, or schedule background checks every 5 minutes with the macOS LaunchAgent. Advisory hooks warn your agent and trigger detached cleanup without blocking; desktop notifications keep you informed when space is low or recovered. [Hook and LaunchAgent setup](docs/setup.md#connect-agent-hooks)

[Publish a release to PyPI](docs/setup.md#publish-a-release-to-pypi) · [Contributing and running checks](CONTRIBUTING.md)
