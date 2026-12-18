# Workspace Storage Guard — Native Desktop UI (Optional)

An optional, pure-native Rust desktop app (`eframe` / `egui`, no webview) that connects to the `storage-guard` core service via `--json`.

## Run from checkout

```sh
cd desktop
cargo run
```

By default, when launched from `desktop/`, it uses `../.venv/bin/python ../storage_guard.py` if present, otherwise `storage-guard` on `PATH` (or set `WSG_BIN=/path/to/storage-guard`).
