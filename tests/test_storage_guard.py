import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import storage_guard as guard


class StorageGuardTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / "config.json"
        self.project = self.root / "example"
        self.debug = self.project / "target/debug"
        self.debug.mkdir(parents=True)
        (self.project / "target/CACHEDIR.TAG").write_text(
            "Signature: 8a477f597d28d172789f06886806bc55\n"
        )
        (self.project / "Cargo.toml").write_text(
            '[package]\nname = "fixture"\nversion = "0.1.0"\nedition = "2021"\n'
        )
        (self.project / "src").mkdir()
        (self.project / "src/lib.rs").write_text("pub fn fixture() {}\n")
        (self.project / ".gitignore").write_text("/target/\n")
        self.run_in_project("git", "init", "-q")

    def run_in_project(self, *command, env=None):
        return subprocess.run(command, cwd=self.project, env=env, check=True, capture_output=True)

    def recover(self, cargo=None):
        return guard.recover(self.config, self.root, 40 * guard.GIB, 60 * guard.GIB,
                             [Path("example")], cargo, False)

    def test_scan_cli_respects_depth_and_rejects_invalid_values(self):
        nested = self.project / "scan-parent" / "scan-child"
        nested.mkdir(parents=True)
        self.config.write_text(json.dumps({
            "workspace": str(self.root), "min_free_gib": 1, "target_free_gib": 1,
        }))
        command = [sys.executable, str(Path(guard.__file__).resolve()), "--config", str(self.config), "scan"]
        default = subprocess.run(command, capture_output=True, text=True, check=True)
        deeper = subprocess.run([*command, "--depth", "3"], capture_output=True, text=True, check=True)
        root_only = subprocess.run([*command, "--depth", "0"], capture_output=True, text=True, check=True)
        invalid = subprocess.run([*command, "--depth", "-1"], capture_output=True, text=True)
        self.assertIn(str(nested.parent), default.stdout)
        self.assertNotIn(str(nested), default.stdout)
        self.assertIn(str(nested), deeper.stdout)
        self.assertNotIn(str(nested.parent), root_only.stdout)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("non-negative integer", invalid.stderr)

    def test_scan_shows_terminal_progress_without_changing_results(self):
        output = f"1024\t{self.root}\n"
        progress = io.StringIO()

        def scan_output(*args, **kwargs):
            self.assertIn("Scanning workspace... 0s elapsed", progress.getvalue())
            return output

        with patch.object(progress, "isatty", return_value=True), \
                contextlib.redirect_stderr(progress), \
                patch.object(guard.subprocess, "check_output", side_effect=scan_output):
            result = guard.scan(self.root)
        self.assertIn(str(self.root), result)
        self.assertTrue(progress.getvalue().endswith("\n"))

        progress = io.StringIO()
        with contextlib.redirect_stderr(progress), \
                patch.object(guard.subprocess, "check_output", return_value=output):
            self.assertEqual(guard.scan(self.root), result)
        self.assertEqual(progress.getvalue(), "")

    def test_scan_caches_reports_external_usage_and_unavailable_tools(self):
        build = self.root / "build-cache"
        modules = self.root / "module-cache"
        build.mkdir()
        modules.mkdir()
        commands = {"go-build": ("go", "env", "GOCACHE"), "go-modules": ("go", "env", "GOMODCACHE"),
                    "npm": ("npm", "config", "get", "cache"), "pip": ("pip3", "cache", "dir")}

        def find_tool(name):
            return f"/bin/{name}" if name in ("go", "npm") else None

        def get_path(command, *args, **kwargs):
            return {"GOCACHE": str(build), "GOMODCACHE": str(modules), "cache": "relative"}[command[-1]]

        with patch.object(guard, "CACHE_SCAN_COMMANDS", commands), \
                patch.object(guard.shutil, "which", side_effect=find_tool), \
                patch.object(guard, "run_local", side_effect=get_path), \
                patch.object(guard, "directory_bytes", side_effect=lambda path, _: (
                    2 * guard.GIB if path == modules else guard.GIB)), \
                patch.dict(os.environ, {"CARGO_HOME": str(self.root / "missing-cargo")}):
            result = guard.scan_caches(time.monotonic() + 10)
        self.assertIn(f"go-build: 1.0 GiB ({build})", result)
        self.assertIn(f"go-modules: 2.0 GiB ({modules})", result)
        self.assertLess(result.index("go-modules: 2.0 GiB"), result.index("go-build: 1.0 GiB"))
        self.assertIn("npm: cache path unavailable", result)
        self.assertIn("pip: tool unavailable", result)
        self.assertIn("cargo-registry: directory unavailable", result)

    def test_healthy_disk_skips_cleanup(self):
        with patch.object(guard, "free_bytes", return_value=60 * guard.GIB):
            self.assertEqual(self.recover(Path("/missing/cargo")), "")
        self.assertTrue(self.debug.is_dir())

    def test_tracks_and_symlinks_are_ineligible(self):
        device = self.root.stat().st_dev
        self.assertTrue(guard.eligible(self.project, device))
        (self.debug / "keep").touch()
        self.run_in_project("git", "add", "-f", "target/debug/keep")
        with patch.dict(os.environ, {"GIT_INDEX_FILE": str(self.root / "alternate-index")}):
            self.assertFalse(guard.eligible(self.project, device))
        self.debug.rename(self.root / "outside")
        self.debug.symlink_to(self.root / "outside", target_is_directory=True)
        self.assertFalse(guard.eligible(self.project, device))

    def test_disposable_paths_cannot_overlap_cargo_targets(self):
        self.config.write_text(json.dumps({
            "workspace": str(self.root), "min_free_gib": 40, "target_free_gib": 60,
            "cargo_projects": ["example"], "disposable_paths": ["example/TARGET/debug"],
        }))
        with self.assertRaisesRegex(guard.GuardError, "overlaps a Cargo target"):
            guard.read_config(self.config)

    @unittest.skipUnless(shutil.which("lsof"), "lsof unavailable")
    def test_force_cli_cleans_all_eligible_output_above_target(self):
        (self.project / ".gitignore").write_text("/.next/\n/.build/\n")
        outputs = [self.project / name for name in (".next", ".build")]
        old = time.time() - 2 * 86400
        for output in outputs:
            output.mkdir()
            os.utime(output, (old, old))
        self.config.write_text(json.dumps({
            "workspace": str(self.root), "min_free_gib": 40, "target_free_gib": 60,
            "disposable_paths": [str(output.relative_to(self.root)) for output in outputs],
        }))
        args = ["storage_guard.py", "--config", str(self.config), "guard"]
        with patch.object(guard, "free_bytes", return_value=70 * guard.GIB):
            with patch.object(sys, "argv", args):
                self.assertEqual(guard.main(), 0)
                self.assertTrue(all(output.exists() for output in outputs))
            with patch.object(sys, "argv", [*args, "--force"]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(guard.main(), 0)
        self.assertFalse(any(output.exists() for output in outputs))

    @unittest.skipUnless(shutil.which("lsof"), "lsof unavailable")
    def test_reclaims_stale_ignored_output_without_cargo(self):
        cache = self.project / "node_modules"
        cache.mkdir()
        (self.project / ".gitignore").write_text("/target/\n/node_modules/\n")
        (cache / "contents").touch()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").touch()
        (cache / "link").symlink_to(outside, target_is_directory=True)
        deadline = time.monotonic() + 30
        device = self.root.stat().st_dev
        with self.assertRaisesRegex(guard.GuardError, "past 24 hours"):
            guard.clean_generated(cache, device, deadline)
        old = time.time() - 2 * 86400
        (cache / ".git").touch()
        for file in [cache, *cache.iterdir()]:
            os.utime(file, (old, old), follow_symlinks=False)
        with self.assertRaisesRegex(guard.GuardError, "Git metadata"):
            guard.clean_generated(cache, device, deadline)
        (cache / ".git").unlink()
        os.utime(cache, (old, old))
        with subprocess.Popen(["sleep", "10"], cwd=self.project) as running:
            try:
                with self.assertRaisesRegex(guard.GuardError, "process is working"):
                    guard.clean_generated(cache, device, deadline)
            finally:
                running.terminate()
        with patch.object(guard, "free_bytes", side_effect=lambda _: (
                30 if cache.exists() else 65) * guard.GIB):
            output = guard.recover(self.config, self.root, 40 * guard.GIB, 60 * guard.GIB,
                                   [Path("example")], Path("/missing/cargo"), False,
                                   [Path("example/node_modules")])
        self.assertIn("65.0 GiB", output)
        self.assertFalse(cache.exists())
        self.assertTrue((outside / "keep").exists())
        self.assertTrue(self.debug.exists())

    @unittest.skipUnless(shutil.which("cargo"), "Cargo unavailable")
    def test_active_build_defers_and_reports_low_space(self):
        with patch.object(guard, "free_bytes", return_value=30 * guard.GIB), \
                patch.object(guard, "cargo_busy", return_value=True):
            with self.assertRaisesRegex(guard.GuardError, "30.0 GiB free.*compiler process"):
                self.recover()
        self.assertTrue(self.debug.is_dir())

    @unittest.skipUnless(shutil.which("cargo"), "Cargo unavailable")
    def test_reclaims_only_debug_artifacts(self):
        self.run_in_project("cargo", "generate-lockfile", "--offline")
        self.run_in_project("cargo", "build", "--frozen", "--target-dir", "target")
        (self.debug / "discard").touch()
        alternate = self.root / "other output"
        (alternate / "debug").mkdir(parents=True)
        (alternate / "debug/keep").touch()
        for sibling in ("release", "doc", "x86_64-test/debug"):
            directory = self.project / "target" / sibling
            directory.mkdir(parents=True)
            (directory / "keep").touch()
        before = self.run_in_project("git", "status", "--porcelain").stdout
        with patch.dict(os.environ, {"CARGO_TARGET_DIR": str(alternate),
                                     "CARGO_BUILD_BUILD_DIR": str(alternate)}), \
                patch.object(guard, "free_bytes", side_effect=lambda _: (
                    30 if self.debug.exists() else 65) * guard.GIB), \
                patch.object(guard, "cargo_busy", return_value=False):
            self.assertIn("65.0 GiB", self.recover())
        self.assertFalse(self.debug.exists())
        self.assertTrue((alternate / "debug/keep").is_file())
        for sibling in ("release", "doc", "x86_64-test/debug"):
            self.assertTrue((self.project / "target" / sibling / "keep").is_file())
        self.assertEqual(before, self.run_in_project("git", "status", "--porcelain").stdout)

    def test_hook_denial_formats(self):
        for client in ("claude", "codex", "hermes", "copilot", "antigravity"):
            with self.subTest(client=client), contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                code = guard.reply("hook", client, True, "Low space")
                if client == "copilot":
                    self.assertEqual(code, 0)
                    self.assertEqual(json.loads(out.getvalue())["permissionDecision"], "deny")
                elif client == "antigravity":
                    self.assertEqual(code, 0)
                    payload = json.loads(out.getvalue())
                    self.assertEqual(payload["decision"], "deny")
                    self.assertEqual(payload["reason"], "Low space")
                else:
                    self.assertEqual(code, 2)
                    self.assertEqual(err.getvalue().strip(), "Low space")

    def test_hooks_let_storage_tools_run_when_guard_would_block(self):
        minimum = guard.free_bytes(self.root) // guard.GIB + 1
        self.config.write_text(json.dumps({
            "workspace": str(self.root), "min_free_gib": minimum, "target_free_gib": minimum,
            "hook_mode": "enforce",
        }))
        for client, key, prefix in (
            ("claude", "tool_name", "mcp__workspace-storage-guard__"),
            ("codex", "tool_name", "mcp__workspace-storage-guard__"),
            ("copilot", "toolName", "workspace-storage-guard-"),
            ("hermes", "tool_name", "mcp__workspace_storage_guard__"),
        ):
            with self.subTest(client=client):
                command = [sys.executable, str(Path(guard.__file__).resolve()),
                           "--config", str(self.config), "hook", client]
                for tool in ("storage_status", "scan_storage", "scan_caches", "restore_storage"):
                    reply = subprocess.run(command, input=json.dumps({key: prefix + tool}),
                                           text=True, capture_output=True, check=True)
                    self.assertEqual((reply.stdout, reply.stderr), ("", ""))
                reply = subprocess.run(command, input=json.dumps({key: prefix + "other_tool"}),
                                       text=True, capture_output=True)
                if client == "copilot":
                    self.assertEqual(json.loads(reply.stdout)["permissionDecision"], "deny")
                else:
                    self.assertEqual(reply.returncode, 2)
        command = [sys.executable, str(Path(guard.__file__).resolve()),
                   "--config", str(self.config), "hook", "antigravity"]
        for payload in (
            {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "workspace-storage-guard", "ToolName": "storage_status"}}},
            {"toolCall": {"name": "mcp__workspace-storage-guard__scan_storage"}},
        ):
            reply = subprocess.run(command, input=json.dumps(payload), text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(reply.stdout), {})
        reply = subprocess.run(
            command,
            input=json.dumps({"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "workspace-storage-guard", "ToolName": "other_tool"}}}),
            text=True, capture_output=True, check=True,
        )
        self.assertEqual(json.loads(reply.stdout)["decision"], "deny")

    def test_invalid_config_does_not_deny_tool_calls(self):
        for client in ("claude", "codex", "hermes", "copilot", "antigravity"):
            command = [sys.executable, str(Path(guard.__file__).resolve()),
                       "--config", str(self.config), "hook", client]
            result = subprocess.run(command, input="{}", text=True, capture_output=True, check=True)
            if client == "antigravity":
                self.assertEqual(json.loads(result.stdout), {})
            else:
                self.assertEqual(result.stdout, "")
            self.assertIn("Workspace storage guard:", result.stderr)

    def test_advisory_hook_warns_and_starts_one_detached_cleanup(self):
        with patch.object(guard, "free_bytes", return_value=guard.GIB) as free, \
                patch.object(guard.subprocess, "Popen") as start, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            for _ in range(2):
                guard.advisory_hook(self.config, self.root, 2 * guard.GIB, 3 * guard.GIB, {}, "tool", "codex")
        output = json.loads(out.getvalue())["hookSpecificOutput"]
        self.assertIn("Disk space is low (1.0 GiB free)", output["additionalContext"])
        self.assertIn("Automatic recovery was requested in the background", output["additionalContext"])
        self.assertIn("check storage_status", output["additionalContext"])
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0][-3:], ["background", "--hook-client", "codex"])
        self.assertTrue(start.call_args.kwargs["start_new_session"])
        free.assert_called_once_with(self.root)

        with patch.object(guard, "free_bytes", return_value=guard.GIB), \
                patch.object(guard.subprocess, "Popen") as start, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            guard.advisory_hook(self.config, self.root, 2 * guard.GIB, 3 * guard.GIB,
                                {}, "session-start", "codex")
        self.assertIn("recently requested", json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"])
        start.assert_not_called()

    def test_background_hook_results_report_success_and_failure_once(self):
        config = (self.root, 2 * guard.GIB, 3 * guard.GIB, [], None, [], {})
        cases = (("claude", "tool"), ("claude", "session-start"),
                 ("codex", "tool"), ("codex", "session-start"),
                 ("copilot", "session-start"), ("copilot", "post-tool"), ("hermes", "model"),
                 ("antigravity", "session-start"), ("antigravity", "model"))
        for client, event in cases:
            for result in ("Cleaned output. Skipped cache: active work.", guard.GuardError("Still low")):
                with self.subTest(client=client, event=event, result=result):
                    argv = ["storage_guard", "--config", str(self.config), "background", "--hook-client", client]
                    with patch.object(guard.sys, "argv", argv), patch.object(guard, "read_config", return_value=config), \
                            patch.object(guard, "recover", side_effect=result if isinstance(result, Exception) else None,
                                         return_value=result), patch.object(guard, "notify_cleanup") as notify, \
                            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(guard.main(), 2 if isinstance(result, Exception) else 0)
                        notify.assert_called_once()
                    out = io.StringIO()
                    with patch.object(guard, "free_bytes", return_value=4 * guard.GIB), \
                            contextlib.redirect_stdout(out):
                        guard.advisory_hook(self.config, self.root, 2 * guard.GIB, 3 * guard.GIB, {}, event, client)
                    payload = json.loads(out.getvalue())
                    if client == "antigravity":
                        context = payload["injectSteps"][0]["systemMessage"]["systemMessage"]
                    else:
                        context = payload.get("hookSpecificOutput", payload).get("additionalContext", payload.get("context"))
                    self.assertIn("Cleanup failed: Still low" if isinstance(result, Exception) else result, context)
                    if isinstance(result, Exception):
                        self.assertIn("Retry normal recovery when the reported conditions change", context)
                        self.assertIn("do not force cleanup without an explicit user request", context)
                    self.assertEqual(guard.take_hook_result(self.config, client, event), "")

    def test_advisory_hook_reports_when_recovery_cannot_start(self):
        with patch.object(guard, "free_bytes", return_value=guard.GIB), \
                patch.object(guard.subprocess, "Popen", side_effect=OSError("unavailable")), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            guard.advisory_hook(self.config, self.root, 2 * guard.GIB, 3 * guard.GIB, {}, "tool", "codex")
        context = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Could not request automatic recovery", context)
        self.assertIn("restore_storage without force", context)

    def test_hook_result_cooldown_expiry_and_client_isolation(self):
        guard.save_hook_result(self.config, "codex", "First result, much longer")
        guard.save_hook_result(self.config, "codex", "Short")
        guard.save_hook_result(self.config, "copilot", "Copilot result")
        self.assertEqual(guard.take_hook_result(self.config, "copilot", "tool"), "")
        with guard.due(self.config.with_name("hook-tool.lock"), 0) as fd:
            os.pwrite(fd, b"\n", 0)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            guard.advisory_hook(self.config, self.root, 2 * guard.GIB, 3 * guard.GIB, {}, "tool", "codex")
        self.assertIn("Storage recovery: Short", json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(guard.take_hook_result(self.config, "copilot", "post-tool"), "Copilot result")
        guard.save_hook_result(self.config, "codex", "Expired")
        old = time.time() - 3601
        os.utime(self.config.with_name("hook-result-codex.lock"), (old, old))
        self.assertEqual(guard.take_hook_result(self.config, "codex", "tool"), "")
        self.assertEqual(guard.take_hook_result(self.config, "codex", "tool"), "")

    def test_background_noop_and_mailbox_errors_do_not_interrupt(self):
        config = (self.root, 2 * guard.GIB, 3 * guard.GIB, [], None, [], {})
        argv = ["storage_guard", "--config", str(self.config), "background", "--hook-client", "codex"]
        with patch.object(guard.sys, "argv", argv), patch.object(guard, "read_config", return_value=config), \
                patch.object(guard, "notify_cleanup") as notify, contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            with patch.object(guard, "recover", return_value=""), patch.object(guard, "save_hook_result") as save:
                self.assertEqual(guard.main(), 0)
                save.assert_not_called()
            with patch.object(guard, "recover", return_value="Cleaned"), \
                    patch.object(guard, "save_hook_result", side_effect=OSError("unavailable")):
                self.assertEqual(guard.main(), 0)
            self.assertEqual(notify.call_count, 2)
        with patch.object(guard, "take_hook_result", side_effect=OSError("unavailable")), \
                patch.object(guard, "free_bytes", return_value=4 * guard.GIB), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            guard.advisory_hook(self.config, self.root, 2 * guard.GIB, 3 * guard.GIB, {}, "tool", "codex")

    def test_session_start_includes_status_with_an_enforcing_config(self):
        with patch.object(guard, "free_bytes", return_value=4 * guard.GIB), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            guard.advisory_hook(self.config, self.root, 2 * guard.GIB, 3 * guard.GIB,
                                {"hook_mode": "enforce"}, "session-start", "copilot")
        self.assertIn("Cleanup starts below 2 GiB", json.loads(out.getvalue())["additionalContext"])

    def test_memory_warning_lists_process_names_by_resident_size(self):
        with patch.object(guard, "memory_used_pct", return_value=91), \
                patch.object(guard.subprocess, "check_output", return_value="1024 /first/small\n2048 /second/large\n"):
            message = guard.memory_message(85)
            self.assertIn("large (2 MiB), small (1 MiB)", message)
            self.assertNotIn("/second/", message)
            self.assertEqual(guard.memory_message(95), "")

    def test_background_notification_is_rate_limited(self):
        data = {"notify": True, "notify_cooldown_min": 30}
        with patch.object(guard.sys, "platform", "linux"), \
                patch.object(guard, "free_bytes", return_value=guard.GIB), \
                patch.object(guard.subprocess, "run") as notify:
            for _ in range(2):
                guard.notify_cleanup(self.config, self.root, 2 * guard.GIB, data)
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0][0], "notify-send")
        self.assertIn("1.0 GiB free", notify.call_args.args[0][-1])

    def test_cli_test_notification_reports_success_and_errors(self):
        self.config.write_text(json.dumps({
            "workspace": str(self.root), "min_free_gib": 1, "target_free_gib": 1, "notify": True,
        }))
        argv = ["storage_guard", "--config", str(self.config), "test-notification"]
        with patch.object(guard.sys, "argv", argv), patch.object(guard.sys, "platform", "darwin"), \
                patch.object(guard.subprocess, "run") as notify, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(guard.main(), 0)
            self.assertIn("Test notification submitted", out.getvalue())
            self.assertIn("This is a test notification.", notify.call_args.args[0][-1])
            notify.side_effect = OSError("notification unavailable")
            self.assertEqual(guard.main(), 2)
            self.assertIn("notification unavailable", err.getvalue())
            self.config.write_text(json.dumps({
                "workspace": str(self.root), "min_free_gib": 1, "target_free_gib": 1, "notify": False,
            }))
            self.assertEqual(guard.main(), 2)
            self.assertIn('Enable "notify"', err.getvalue())
            self.assertEqual(notify.call_count, 2)

    def test_enforcing_hook_notifies_cleanup_outcomes(self):
        data = {"notify": True, "hook_mode": "enforce"}
        config = (self.root, 2 * guard.GIB, 3 * guard.GIB, [], None, [], data)
        argv = ["storage_guard", "--config", str(self.config), "hook", "codex"]
        with patch.object(guard.sys, "argv", argv), patch.object(guard, "storage_tool_call", return_value=False), \
                patch.object(guard, "read_config", return_value=config), \
                patch.object(guard, "notify_cleanup") as notify, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with patch.object(guard, "recover", return_value=""):
                self.assertEqual(guard.main(), 0)
                notify.assert_not_called()
            with patch.object(guard, "recover", return_value="Cleaned output."):
                self.assertEqual(guard.main(), 0)
                self.assertEqual(notify.call_args.args[-1], "Cleaned output.")
                self.assertFalse(notify.call_args.kwargs["manual"])
            with patch.object(guard, "recover", side_effect=guard.GuardError("Still low")):
                self.assertEqual(guard.main(), 2)
                self.assertEqual(notify.call_args.args[-1], "Cleanup failed: Still low")
            notify.side_effect = OSError("notification unavailable")
            with patch.object(guard, "recover", return_value="Cleaned output."):
                self.assertEqual(guard.main(), 0)

    def test_cleanup_notifications_report_results_and_failures(self):
        data = {"notify": True, "notify_cooldown_min": 30}
        config = (self.root, 2 * guard.GIB, 3 * guard.GIB, [], None, [], data)
        cases = (
            ("background", "Free space was 1.0 GiB before cleanup and 3.0 GiB afterward.\n- Cleaned output.", 0),
            ("guard", "", 0),
            ("guard", guard.GuardError("1.0 GiB free, below the minimum. Skipped output."), 2),
        )
        with patch.object(guard.sys, "platform", "linux"), \
                patch.object(guard, "read_config", return_value=config), \
                patch.object(guard, "free_bytes", return_value=3 * guard.GIB), \
                patch.object(guard.subprocess, "run") as notify, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for mode, result, status in cases:
                with self.subTest(mode=mode, result=result), \
                        patch.object(guard.sys, "argv", ["storage_guard", "--config", str(self.config), mode]), \
                        patch.object(guard, "recover", side_effect=result if isinstance(result, Exception) else None,
                                     return_value=result):
                    self.assertEqual(guard.main(), status)
            self.assertEqual(notify.call_count, 3)
            self.assertIn("Cleaned output.", notify.call_args_list[0].args[0][-1])
            self.assertIn("No cleanup needed.", notify.call_args_list[1].args[0][-1])
            self.assertIn("Cleanup failed: 1.0 GiB free", notify.call_args_list[2].args[0][-1])

            with patch.object(guard.sys, "argv", ["storage_guard", "guard", "--dry-run"]), \
                    patch.object(guard, "recover", return_value="Preview"):
                self.assertEqual(guard.main(), 0)
            self.assertEqual(notify.call_count, 3)

    def test_optional_cleanup_config_rejects_unknown_actions(self):
        data = {"workspace": str(self.root), "min_free_gib": 1, "target_free_gib": 2}
        for settings in ({"cache_cleanup": ["everything"]}, {"containers": {"enabled": "yes"}},
                         {"containers": {"prune_volumes": True}}, {"containers": {"runtime": "remote"}}):
            with self.subTest(settings=settings):
                self.config.write_text(json.dumps({**data, **settings}))
                with self.assertRaises(guard.GuardError):
                    guard.read_config(self.config)

    def test_caches_run_after_workspace_cleanup_and_stop_at_target(self):
        free = 1 * guard.GIB

        def clean(name, filesystem, deadline):
            nonlocal free
            self.assertEqual(name, "npm")
            generated.assert_called_once()
            free = 3 * guard.GIB

        settings = {"cache_cleanup": ["npm", "pip"], "containers": {"enabled": True}}
        with patch.object(guard, "free_bytes", side_effect=lambda _: free), \
                patch.object(guard, "clean_generated") as generated, \
                patch.object(guard, "clean_cache", side_effect=clean) as cache, \
                patch.object(guard, "clean_containers") as containers:
            result = guard.recover(self.config, self.root, 2 * guard.GIB, 3 * guard.GIB, [],
                                   None, False, [Path("generated")], data=settings)
            cache.assert_called_once()
            containers.assert_not_called()
            guard.recover(self.config, self.root, 2 * guard.GIB, 3 * guard.GIB, [],
                          None, False, force=True, data=settings)
            cache.assert_called_once()
            containers.assert_not_called()
        self.assertIn("3.0 GiB afterward", result)

    def test_active_work_blocks_cleanup_and_dry_run(self):
        deadline = time.monotonic() + 30
        filesystem = self.root.stat().st_dev
        commands = {
            "go-build": "/usr/local/bin/go build ./...",
            "uv": "/usr/local/bin/uv pip install requests",
            "npm": "/usr/bin/node /usr/local/lib/npm-cli.js install",
            "pnpm-store": "/usr/bin/node /usr/local/bin/pnpm.cjs install",
        }
        cache = self.root / "uv-cache"
        cache.mkdir()
        shutil.copyfile(self.project / "target/CACHEDIR.TAG", cache / "CACHEDIR.TAG")
        with patch.object(guard.shutil, "which", return_value="/bin/tool"), \
                patch.object(guard, "run_local", return_value=str(cache)) as run:
            for name, command in commands.items():
                with self.subTest(name=name), patch.object(guard.subprocess, "run", return_value=
                        subprocess.CompletedProcess(["ps"], 0, stdout=command)):
                    with self.assertRaisesRegex(guard.GuardError, "Active .* work is running"):
                        guard.clean_cache(name, filesystem, deadline)
                    self.assertIn("Active", guard.preview_cache(name, filesystem, deadline))
            self.assertEqual([call.args[0] for call in run.call_args_list], [["/bin/tool", "cache", "dir"]])

        with patch.object(guard, "local_container_runtime", return_value=(["docker"], [], "")), \
                patch.object(guard.subprocess, "run", return_value=
                             subprocess.CompletedProcess(["ps"], 0, stdout="/usr/bin/docker build .")), \
                patch.object(guard, "run_local") as run:
            self.assertIn("Active docker work", guard.clean_containers(self.root, 1, {}, deadline)[0])
            self.assertIn("Active docker work", guard.preview_containers({}, deadline))
            run.assert_not_called()

    def test_active_work_check_fails_closed_and_ignores_unrelated_commands(self):
        deadline = time.monotonic() + 30
        with patch.object(guard.subprocess, "run", return_value=
                          subprocess.CompletedProcess(["ps"], 0, stdout="/usr/bin/echo go build\n")):
            guard.check_active_work("go-build", deadline)
        for failure in (OSError("ps unavailable"), subprocess.TimeoutExpired("ps", 5),
                        subprocess.CalledProcessError(1, "ps")):
            with self.subTest(failure=failure), patch.object(guard.subprocess, "run", side_effect=failure):
                with self.assertRaisesRegex(guard.GuardError, "Could not check active work"):
                    guard.check_active_work("uv", deadline)
        with patch.object(guard.subprocess, "run", side_effect=OSError("ps unavailable")), \
                patch.object(guard.shutil, "which", return_value="/bin/go"), \
                patch.object(guard, "local_container_runtime", return_value=(["docker"], [], "")), \
                patch.object(guard, "run_local") as run:
            with self.assertRaisesRegex(guard.GuardError, "Could not check active work"):
                guard.clean_cache("go-build", self.root.stat().st_dev, deadline)
            self.assertIn("Could not check active work", guard.preview_cache("go-build", 0, deadline))
            self.assertIn("Could not check active work", guard.clean_containers(self.root, 1, {}, deadline)[0])
            self.assertIn("Could not check active work", guard.preview_containers({}, deadline))
            run.assert_not_called()

    def test_cache_preview_reports_size_without_promising_reclaimable_bytes(self):
        deadline = time.monotonic() + 30
        with patch.object(guard.shutil, "which", return_value="/bin/pnpm"), \
                patch.object(guard, "check_active_work"), \
                patch.object(guard, "run_local", return_value=str(self.root)), \
                patch.object(guard, "directory_bytes", return_value=2 * guard.GIB):
            preview = guard.preview_cache("pnpm-store", self.root.stat().st_dev, deadline)
        self.assertIn("cache size 2.0 GiB, not necessarily all reclaimable", preview)

    def test_missing_cache_tool_is_skipped(self):
        with patch.object(guard.shutil, "which", return_value=None), \
                patch.object(guard, "run_local") as run:
            guard.clean_cache("npm", self.root.stat().st_dev, time.monotonic() + 30)
        run.assert_not_called()

    @patch.object(guard, "check_active_work", lambda *args: None)
    def test_uv_cleanup_requires_a_tagged_cache_outside_the_running_environment(self):
        cache = self.root / "uv cache"
        cache.mkdir()
        (cache / "unrelated").touch()
        lookup = ["/bin/uv", "cache", "dir"]
        deadline = time.monotonic() + 30
        filesystem = self.root.stat().st_dev
        with patch.object(guard.shutil, "which", return_value="/bin/uv"), \
                patch.object(guard, "run_local", return_value=f"{cache}\n") as run:
            with patch.object(guard.sys, "prefix", str(cache / "tool-env")):
                with self.assertRaisesRegex(guard.GuardError, "contains the running guard"):
                    guard.clean_cache("uv", filesystem, deadline)
            self.assertEqual([call.args[0] for call in run.call_args_list], [lookup])
            run.reset_mock()
            with self.assertRaisesRegex(guard.GuardError, "missing a valid cache tag"):
                guard.clean_cache("uv", filesystem, deadline)
            self.assertEqual([call.args[0] for call in run.call_args_list], [lookup])
            run.reset_mock()
            shutil.copyfile(self.project / "target/CACHEDIR.TAG", cache / "CACHEDIR.TAG")
            guard.clean_cache("uv", filesystem, deadline)
            self.assertEqual([call.args[0] for call in run.call_args_list], [
                lookup, ["/bin/uv", "cache", "clean", "--cache-dir", str(cache)],
            ])

    def test_simulator_cleanup_requires_simctl(self):
        deadline = time.monotonic() + 30
        with patch.object(guard.sys, "platform", "darwin"), \
                patch.object(guard.shutil, "which", return_value="/usr/bin/xcrun"), \
                patch.object(guard, "run_local") as run:
            run.side_effect = subprocess.CalledProcessError(1, "xcrun")
            guard.clean_cache("xcode-unavailable-simulators", self.root.stat().st_dev, deadline)
            run.assert_called_once_with(["/usr/bin/xcrun", "--find", "simctl"], deadline)
            run.reset_mock(side_effect=True)
            guard.clean_cache("xcode-unavailable-simulators", self.root.stat().st_dev, deadline)
            self.assertEqual(run.call_args.args[0], ["/usr/bin/xcrun", "simctl", "delete", "unavailable"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS DerivedData")
    def test_xcode_cleanup_removes_only_stale_standard_cache_contents(self):
        directory = self.root / "Library/Developer/Xcode/DerivedData"
        directory.mkdir(parents=True)
        (directory / "build").touch()
        old = time.time() - 2 * 86400
        filesystem = self.root.stat().st_dev
        deadline = time.monotonic() + 30
        original_run = subprocess.run

        def run(command, **kwargs):
            if command[0] == "pgrep":
                return subprocess.CompletedProcess(command, 1)
            return original_run(command, **kwargs)

        with patch.object(Path, "home", return_value=self.root), \
                patch.object(guard.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(guard.GuardError, "recent changes"):
                guard.clean_cache("xcode-derived-data", filesystem, deadline)
            for path in (directory, directory / "build"):
                os.utime(path, (old, old))
            guard.clean_cache("xcode-derived-data", filesystem, deadline)
        self.assertEqual(list(directory.iterdir()), [])

    def test_docker_requires_a_unix_socket_and_pins_it(self):
        deadline = time.monotonic() + 30
        # Use a short path for macOS's Unix socket limit.
        with tempfile.TemporaryDirectory(dir="/tmp") as temp, socket.socket(socket.AF_UNIX) as endpoint:
            socket_path = Path(temp).resolve() / "docker.sock"
            endpoint.bind(str(socket_path))
            with patch.dict(os.environ, {"DOCKER_HOST": ""}), \
                    patch.object(guard.shutil, "which", return_value="/bin/docker"), \
                    patch.object(guard, "run_local", side_effect=["example", f"unix://{socket_path}"]):
                docker, _, _ = guard.local_docker(deadline)
            self.assertEqual(docker, ["/bin/docker", "--host", f"unix://{socket_path}"])
        with patch.dict(os.environ, {"DOCKER_HOST": ""}), \
                patch.object(guard.shutil, "which", return_value="/bin/docker"), \
                patch.object(guard, "run_local", side_effect=["example", "ssh://example.test"]):
            self.assertIsNone(guard.local_docker(deadline))

    def test_colima_custom_home_pairs_socket_with_the_profile(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temp, socket.socket(socket.AF_UNIX) as endpoint:
            colima_home = Path(temp).resolve()
            socket_path = colima_home / "dev/docker.sock"
            socket_path.parent.mkdir()
            endpoint.bind(str(socket_path))
            with patch.dict(os.environ, {"COLIMA_HOME": str(colima_home), "DOCKER_HOST": ""}), \
                    patch.object(guard.sys, "platform", "darwin"), \
                    patch.object(guard.shutil, "which", side_effect=lambda tool: "/bin/" + tool), \
                    patch.object(guard, "run_local", side_effect=["custom-context", f"unix://{socket_path}"]):
                _, vm, runtime = guard.local_docker(time.monotonic() + 30)
            self.assertEqual(vm, ["/bin/colima", "--profile", "dev", "ssh", "--"])
            self.assertEqual(runtime, "Colima")

    def test_desktop_status_reports_allocated_disk_blocks_for_the_active_socket(self):
        cases = (
            ("Docker Desktop", ".docker/run/docker.sock",
             "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw"),
            ("OrbStack", ".orbstack/run/docker.sock",
             "Library/Group Containers/HUAQ24HBR6.dev.orbstack/data/data.img"),
        )
        deadline = time.monotonic() + 30
        for name, socket_location, disk_location in cases:
            with self.subTest(runtime=name), tempfile.TemporaryDirectory(dir="/tmp") as temp, \
                    socket.socket(socket.AF_UNIX) as endpoint:
                home = Path(temp).resolve()
                socket_path = home / socket_location
                socket_path.parent.mkdir(parents=True)
                endpoint.bind(str(socket_path))
                alias = home / "docker.sock"
                alias.symlink_to(socket_path)
                disk = home / disk_location
                disk.parent.mkdir(parents=True)
                with disk.open("wb") as file:
                    file.truncate(8 * guard.GIB)
                with patch.dict(os.environ, {"DOCKER_HOST": ""}), \
                        patch.object(Path, "home", return_value=home), \
                        patch.object(guard.sys, "platform", "darwin"), \
                        patch.object(guard.shutil, "which", return_value="/bin/docker"), \
                        patch.object(guard, "run_local", side_effect=[
                            "default", f"unix://{alias}", "engine usage table", "engine usage table",
                        ]):
                    runtime = guard.local_docker(deadline)
                    self.assertEqual(runtime, (["/bin/docker", "--host", f"unix://{socket_path}"], [], name))
                    result = guard.container_status(runtime, "docker", deadline)
                    self.assertIn(f"{name} VM disk occupies 0.0 GiB on macOS.", result)
                    self.assertIn("engine usage table", result)
                    disk.unlink()
                    result = guard.container_status(runtime, "docker", deadline)
                    self.assertIn("engine usage table", result)
                    self.assertNotIn("VM disk occupies", result)

    def test_rancher_finds_rdctl_in_its_user_bin_directory(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temp, socket.socket(socket.AF_UNIX) as endpoint:
            home = Path(temp).resolve()
            socket_path = home / ".rd/docker.sock"
            rdctl = home / ".rd/bin/rdctl"
            rdctl.parent.mkdir(parents=True)
            rdctl.touch(mode=0o700)
            endpoint.bind(str(socket_path))
            with patch.dict(os.environ, {"DOCKER_HOST": "", "PATH": str(rdctl.parent.parent)}), \
                    patch.object(Path, "home", return_value=home), \
                    patch.object(guard.sys, "platform", "darwin"), \
                    patch.object(guard, "run_local", side_effect=["default", f"unix://{socket_path}"]):
                (rdctl.parent.parent / "docker").touch(mode=0o700)
                _, vm, runtime = guard.local_docker(time.monotonic() + 30)
            self.assertEqual(vm, [str(rdctl), "shell"])
            self.assertEqual(runtime, "Rancher Desktop")

    def test_podman_machine_pins_a_local_socket_and_rejects_remote_override(self):
        deadline = time.monotonic() + 30
        with tempfile.TemporaryDirectory(dir="/tmp") as temp, socket.socket(socket.AF_UNIX) as endpoint:
            socket_path = Path(temp) / "podman.sock"
            endpoint.bind(str(socket_path))
            machines = json.dumps([{"Name": "stopped", "Running": False}, {"Name": "dev", "Running": True}])
            with patch.dict(os.environ, {"CONTAINER_HOST": "", "CONTAINER_CONNECTION": ""}), \
                    patch.object(guard.sys, "platform", "darwin"), \
                    patch.object(guard.shutil, "which", return_value="/bin/podman"), \
                    patch.object(guard, "run_local", side_effect=[machines, str(socket_path)]) as run:
                cli, vm, name = guard.local_container_runtime("podman", deadline)
                self.assertEqual(cli, ["/bin/podman", "--url", f"unix://{socket_path}"])
                self.assertEqual(vm, ["/bin/podman", "machine", "ssh", "dev"])
                self.assertEqual(name, "Podman machine dev")
                self.assertEqual(run.call_args.args[0][-1], "dev")
                run.reset_mock()
                with patch.dict(os.environ, {"CONTAINER_HOST": "ssh://example.test"}):
                    self.assertIsNone(guard.local_container_runtime("podman", deadline))
                run.assert_not_called()

    def test_kiri_status_reports_host_disk_usage(self):
        cli = ["docker", "--host", "unix:///tmp/kiri.sock"]
        with patch.object(guard.shutil, "which", return_value="/bin/kiri"), \
                patch.object(guard, "run_local", side_effect=["Taken on macOS   3.0 GB\n", "engine usage"]) as run:
            result = guard.container_status((cli, [], "Kiri"), "docker", time.monotonic() + 30)
        status, usage = run.call_args_list
        self.assertEqual(status.args[0], ["/bin/kiri", "storage", "status"])
        self.assertEqual(status.kwargs["env"]["KIRI_SOCKET"], "/tmp/kiri.sock")
        self.assertEqual(usage.args[0], [*cli, "system", "df"])
        self.assertIn("Taken on macOS   3.0 GB", result)

    def test_container_status_reports_engine_read_only_errors(self):
        cli = ["docker", "--host", "unix:///tmp/docker.sock"]
        error = subprocess.CalledProcessError(1, cli, stderr="mkdir /var/lib/docker: Read-only file system")
        with patch.object(guard, "run_local", side_effect=error):
            result = guard.container_status((cli, [], "OrbStack"), "docker", time.monotonic() + 30)
        self.assertIn("read-only. Free host space, then restart OrbStack.", result)

    def test_container_status_reports_vm_usage_and_emergency_read_only(self):
        runtime = (["docker"], ["rdctl", "shell"], "Rancher Desktop")
        mount = {"filesystems": [{
            "target": "/mnt/data", "fstype": "ext4", "vfs-options": "rw,relatime",
            "fs-options": "rw,emergency_ro",
        }]}
        with patch.object(guard, "run_local", side_effect=[
            subprocess.TimeoutExpired("docker", 1), json.dumps(mount),
            "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            "/dev/vdb 4194304 2097152 2097152 50% /mnt/data",
        ]):
            result = guard.container_status(runtime, "docker", time.monotonic() + 30)
        self.assertIn("2.0 of 4.0 GiB (50%)", result)
        self.assertIn("read-only. Free host space, then restart Rancher Desktop.", result)

    @patch.object(guard, "check_active_work", lambda *args: None)
    def test_container_cleanup_skips_prune_if_vm_is_read_only(self):
        runtime = (["docker"], ["rdctl", "shell"], "Rancher Desktop")
        with patch.object(guard, "local_docker", return_value=runtime), \
                patch.object(guard, "container_data_root", return_value="/var/lib/docker"), \
                patch.object(guard, "vm_mount", return_value=("/mnt/data", True, False)), \
                patch.object(guard, "run_local") as run:
            result = guard.clean_containers(self.root, 3 * guard.GIB, {}, time.monotonic() + 30)
        run.assert_not_called()
        self.assertIn("read-only", result[0])

    @patch.object(guard, "check_active_work", lambda *args: None)
    def test_container_cleanup_stops_at_first_read_only_engine_error(self):
        cli = ["docker", "--host", "unix:///tmp/kiri.sock"]
        commands = [["info", "--format", "{{.DockerRootDir}}"], ["system", "df"], ["image", "prune", "-f"]]
        successful = ["/var/lib/docker", "engine usage"]
        for index, command in enumerate(commands):
            error = subprocess.CalledProcessError(1, [*cli, *command], stderr="read-only file system")
            with self.subTest(command=command), patch.object(guard, "local_docker", return_value=(cli, [], "Kiri")), \
                    patch.object(guard, "free_bytes", return_value=guard.GIB), \
                    patch.object(guard, "run_local", side_effect=[*successful[:index], error]) as run:
                result = guard.clean_containers(self.root, 3 * guard.GIB, {}, time.monotonic() + 30)
            self.assertIn("read-only. Free host space, then restart Kiri.", result[0])
            self.assertEqual([call.args[0] for call in run.call_args_list], [
                [*cli, *called] for called in commands[:index + 1]
            ])

    @patch.object(guard, "check_active_work", lambda *args: None)
    def test_kiri_reclaims_host_space_after_allowlisted_prunes(self):
        cli = ["docker", "--host", "unix:///tmp/kiri.sock"]
        with patch.object(guard, "local_docker", return_value=(cli, [], "Kiri")), \
                patch.object(guard.shutil, "which", return_value="/bin/kiri"), \
                patch.object(guard, "free_bytes", return_value=guard.GIB), \
                patch.object(guard, "run_local", side_effect=["/var/lib/docker", "engine usage", "", "", ""]) as run:
            result = guard.clean_containers(self.root, 3 * guard.GIB, {}, time.monotonic() + 30)
        self.assertEqual(result, [])
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [*cli, "info", "--format", "{{.DockerRootDir}}"],
            [*cli, "system", "df"],
            [*cli, "image", "prune", "-f"],
            [*cli, "builder", "prune", "-f"],
            ["/bin/kiri", "storage", "reclaim"],
        ])
        self.assertEqual(run.call_args.kwargs["env"]["KIRI_SOCKET"], "/tmp/kiri.sock")
        self.assertEqual(run.call_args.kwargs["limit"], 30)

    @patch.object(guard, "check_active_work", lambda *args: None)
    def test_container_cleanup_only_prunes_opted_in_resources_and_trims_verified_mount(self):
        runtime = (["docker"], ["colima", "--profile", "dev", "ssh", "--"], "Colima")
        for stopped in (False, True):
            with self.subTest(stopped=stopped), \
                    patch.object(guard, "local_docker", return_value=runtime), \
                    patch.object(guard, "container_data_root", return_value="/var/lib/docker"), \
                    patch.object(guard, "vm_mount", return_value=("/mnt/data", False, True)), \
                    patch.object(guard, "free_bytes", return_value=guard.GIB), \
                    patch.object(guard, "run_local") as run:
                result = guard.clean_containers(self.root, 3 * guard.GIB, {"prune_stopped": stopped},
                                                time.monotonic() + 30)
            expected = [["docker", "container", "prune", "-f", "--filter", "until=24h"]] if stopped else []
            expected.extend([
                ["docker", "image", "prune", "-f"],
                ["docker", "builder", "prune", "-f"],
                [*runtime[1], "sudo", "-n", "fstrim", "-v", "--", "/mnt/data"],
            ])
            self.assertEqual([call.args[0] for call in run.call_args_list], expected)
            self.assertEqual(result, [])

    @patch.object(guard, "check_active_work", lambda *args: None)
    def test_podman_prune_uses_native_graph_root_and_preserves_other_resources(self):
        cli = ["podman", "--remote=false"]
        deadline = time.monotonic() + 30
        with patch.object(guard, "local_container_runtime", return_value=(cli, [], "")), \
                patch.object(guard, "free_bytes", return_value=guard.GIB), \
                patch.object(guard, "run_local", side_effect=["/var/lib/containers/storage", "", ""]) as run:
            result = guard.clean_containers(self.root, 3 * guard.GIB, {"runtime": "podman", "prune_stopped": True},
                                            deadline)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [*cli, "info", "--format", "{{.Store.GraphRoot}}"],
            [*cli, "container", "prune", "-f", "--filter", "until=24h"],
            [*cli, "image", "prune", "-f"],
        ])
        self.assertEqual(result, [])

    @unittest.skipUnless(shutil.which("lsof") and shutil.which("cargo"), "lsof and Cargo required")
    @patch.object(guard, "check_active_work", lambda *args: None)
    def test_dry_run_previews_eligible_and_skipped_targets_without_deleting(self):
        (self.project / ".gitignore").write_text("/target/\n/stale/\n/recent/\n")
        stale = self.project / "stale"
        recent = self.project / "recent"
        unignored = self.project / "unignored"
        for directory in (stale, recent, unignored):
            directory.mkdir()
            (directory / "data.bin").write_bytes(b"x" * 4096)
        old = time.time() - 2 * 86400
        for path in (stale, stale / "data.bin"):
            os.utime(path, (old, old))
        (self.debug / "artifact.bin").write_bytes(b"y" * 8192)
        broken_cargo = self.root / "not-cargo"
        broken_cargo.mkdir()

        self.config.write_text(json.dumps({
            "workspace": str(self.root), "min_free_gib": 40, "target_free_gib": 60,
            "cargo_projects": ["example", "not-cargo"],
            "disposable_paths": [
                "example/stale", "example/recent", "example/unignored", "example/missing",
            ],
            "cache_cleanup": ["npm"],
            "containers": {"enabled": True, "runtime": "docker", "prune_stopped": True},
        }))
        runtime = (["docker"], ["colima", "--profile", "dev", "ssh", "--"], "Colima")
        original_which = shutil.which
        args = ["storage_guard.py", "--config", str(self.config), "guard", "--dry-run"]
        with patch.object(guard, "free_bytes", return_value=30 * guard.GIB), \
                patch.object(guard, "cargo_busy", return_value=False), \
                patch.object(guard.shutil, "which", side_effect=lambda name: (
                    None if name == "npm" else original_which(name)
                )), \
                patch.object(guard, "local_docker", return_value=runtime), \
                patch.object(guard, "container_data_root", return_value="/var/lib/docker"), \
                patch.object(guard, "vm_mount", return_value=("/mnt/data", False, True)), \
                patch.object(sys, "argv", args), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(guard.main(), 0)
        preview = out.getvalue()
        self.assertIn("Dry run (no files deleted): 30.0 GiB free is below the 40 GiB minimum", preview)
        self.assertIn("Estimated eligible workspace output:", preview)
        self.assertIn("Would clean example/target/debug (", preview)
        self.assertIn("Skipped not-cargo: missing Cargo.toml.", preview)
        self.assertIn("Would clean example/stale (", preview)
        self.assertIn("Skipped example/recent: Contains files modified in the past 24 hours.", preview)
        self.assertIn("Skipped example/unignored: not ignored by Git.", preview)
        self.assertIn("Skipped example/missing: does not exist.", preview)
        self.assertIn("Skipped cache npm: npm is unavailable.", preview)
        self.assertIn(
            "Would clean Colima container resources "
            "(stopped containers >24h, dangling images, build cache, VM ext4 trim).",
            preview,
        )
        self.assertTrue(self.debug.exists())
        self.assertTrue(stale.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(unignored.exists())

    @unittest.skipUnless(shutil.which("lsof"), "lsof unavailable")
    def test_dry_run_above_target_notes_threshold_gates(self):
        (self.project / ".gitignore").write_text("/target/\n/stale/\n")
        stale = self.project / "stale"
        stale.mkdir()
        old = time.time() - 2 * 86400
        os.utime(stale, (old, old))
        settings = {"cache_cleanup": ["npm"], "containers": {"enabled": True, "runtime": "docker"}}
        with patch.object(guard, "free_bytes", return_value=65 * guard.GIB):
            preview = guard.recover(
                self.config, self.root, 40 * guard.GIB, 60 * guard.GIB, [], None, False,
                [Path("example/stale")], dry_run=True, data=settings,
            )
        self.assertIn("Normal cleanup would skip; pass force to clean eligible workspace outputs.", preview)
        self.assertIn("Would clean example/stale", preview)
        self.assertIn("Skipped caches (npm): free space meets the 60 GiB target.", preview)
        self.assertIn("Skipped containers (docker): free space meets the 60 GiB target.", preview)
        self.assertTrue(stale.exists())

    @unittest.skipUnless(shutil.which("lsof"), "lsof unavailable")
    def test_live_cleanup_reports_cleaned_items_and_skip_reasons(self):
        (self.project / ".gitignore").write_text("/target/\n/stale/\n")
        stale = self.project / "stale"
        unignored = self.project / "unignored"
        stale.mkdir()
        unignored.mkdir()
        old = time.time() - 2 * 86400
        os.utime(stale, (old, old))
        with patch.object(guard, "directory_bytes", return_value=4 * guard.KIB), \
                patch.object(guard, "free_bytes", side_effect=lambda _: (
                35 if stale.exists() else 45) * guard.GIB):
            result = guard.recover(
                self.config, self.root, 40 * guard.GIB, 60 * guard.GIB, [], None, False,
                [Path("example/stale"), Path("example/unignored"), Path("example/absent")],
            )
        self.assertIn("Cleaned example/stale (+4 KiB).", result)
        self.assertIn("Skipped example/unignored: not ignored by Git.", result)
        self.assertNotIn("example/absent", result)
        self.assertFalse(stale.exists())
        self.assertTrue(unignored.exists())

    def test_recent_directory_is_not_eligible_even_with_old_files(self):
        directory = self.project / "node_modules"
        directory.mkdir()
        (directory / "old").touch()
        old = time.time() - 2 * 86400
        os.utime(directory / "old", (old, old))
        os.utime(directory, (time.time(), time.time()))
        (self.project / ".gitignore").write_text("/node_modules/\n")
        deadline = time.monotonic() + 30
        with self.assertRaisesRegex(guard.GuardError, "past 24 hours"):
            guard.check_generated(directory, self.root.stat().st_dev, deadline, b"")

    def test_lsof_failure_does_not_allow_cleanup(self):
        directory = self.project / "generated"
        directory.mkdir()
        (self.project / ".gitignore").write_text("/generated/\n")
        old = time.time() - 2 * 86400
        os.utime(directory, (old, old))
        with patch.object(guard, "lsof_cwd_snapshot", side_effect=OSError("lsof unavailable")), \
                patch.object(guard, "free_bytes", return_value=65 * guard.GIB):
            preview = guard.recover(self.config, self.root, 40 * guard.GIB, 60 * guard.GIB, [], None, False,
                                    [Path("example/generated")], dry_run=True)
            result = guard.recover(self.config, self.root, 40 * guard.GIB, 60 * guard.GIB, [], None, False,
                                   [Path("example/generated")], force=True)
        self.assertIn("Could not check for processes", preview)
        self.assertIn("lsof unavailable", result)
        self.assertTrue(directory.is_dir())

    @unittest.skipUnless(shutil.which("lsof"), "lsof unavailable")
    def test_live_cleanup_checks_processes_for_each_path(self):
        (self.project / ".gitignore").write_text("/one/\n/two/\n")
        paths = [self.project / "one", self.project / "two"]
        for path in paths:
            path.mkdir()
            os.utime(path, (time.time() - 2 * 86400, time.time() - 2 * 86400))
        with patch.object(guard, "lsof_cwd_snapshot", return_value=b"") as snapshot, \
                patch.object(guard, "free_bytes", return_value=65 * guard.GIB):
            guard.recover(
                self.config, self.root, 40 * guard.GIB, 60 * guard.GIB, [], None, False,
                [Path("example/one"), Path("example/two")],
                force=True,
            )
        self.assertEqual(snapshot.call_count, 2)
        self.assertFalse(any(path.exists() for path in paths))

    def test_measured_size_is_reported_when_free_space_falls(self):
        directory = self.project / "generated"
        directory.mkdir()
        (directory / "data").write_bytes(b"x" * 4096)
        (self.project / ".gitignore").write_text("/generated/\n")
        old = time.time() - 2 * 86400
        os.utime(directory / "data", (old, old))
        os.utime(directory, (old, old))
        with patch.object(guard, "directory_bytes", return_value=8 * guard.MIB), \
                patch.object(guard, "free_bytes", side_effect=lambda _: (
                    50 if directory.exists() else 49) * guard.GIB):
            result = guard.recover(
                self.config, self.root, 40 * guard.GIB, 60 * guard.GIB, [], None, False,
                [Path("example/generated")],
                force=True,
            )
        self.assertIn("Cleaned example/generated (+8.0 MiB).", result)

    def test_go_modcache_requires_pkg_mod_under_home(self):
        fake_home = (self.root / "home").resolve()
        modcache = fake_home / "go/pkg/mod"
        outside = (self.root / "outside/pkg/mod").resolve()
        modcache.mkdir(parents=True)
        outside.mkdir(parents=True)
        with patch.object(guard.Path, "home", return_value=fake_home):
            with patch.object(guard, "run_local", return_value=str(modcache)):
                self.assertEqual(guard.resolve_go_modcache("/bin/go", time.monotonic() + 10, fake_home, {}), modcache)
            with patch.object(guard, "run_local", return_value=str(outside)):
                with self.assertRaises(guard.GuardError):
                    guard.resolve_go_modcache("/bin/go", time.monotonic() + 10, fake_home, {})

    def test_directory_cache_cleanup_removes_contents_and_respects_active_work(self):
        cache_root = self.root / "caches"
        pw = cache_root / "ms-playwright"
        pw.mkdir(parents=True)
        (pw / "chromium").write_text("cached")
        with patch.object(guard, "user_cache_root", return_value=cache_root), \
                patch.object(guard, "check_active_work", side_effect=guard.GuardError("Active playwright work")):
            preview = guard.preview_cache("playwright", self.root.stat().st_dev, time.monotonic() + 10)
            self.assertIn("Skipped cache playwright", preview)
            self.assertTrue((pw / "chromium").exists())
        with patch.object(guard, "user_cache_root", return_value=cache_root), \
                patch.object(guard, "check_active_work", return_value=None):
            cleaned = guard.clean_cache("playwright", self.root.stat().st_dev, time.monotonic() + 10)
            self.assertTrue(cleaned)
            self.assertTrue(pw.is_dir())
            self.assertFalse((pw / "chromium").exists())

    def test_scan_summarizes_ignored_repo_outputs_and_ai_worktrees(self):
        ignored_dir = self.project / "node_modules"
        ignored_dir.mkdir()
        (self.project / ".gitignore").write_text("node_modules/\n")
        codex_home = self.root / "codex"
        wt_root = codex_home / "worktrees"
        wt_root.mkdir(parents=True)
        wt = wt_root / "session-1"
        self.run_in_project("git", "worktree", "add", "-b", "wt-scan", str(wt))
        with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}), \
                patch.object(guard, "directory_bytes", return_value=3 * guard.GIB):
            result = guard.scan(self.root, depth=1)
        self.assertIn("Git repositories with ignored build/dependency output:", result)
        self.assertIn("example: 3.0 GiB (node_modules 3.0 GiB)", result)
        self.assertIn("AI worktrees (oldest first):", result)
        self.assertIn(str(wt), result)

    def test_worktree_cleanup_removes_clean_idle_worktree_and_skips_dirty(self):
        wt_root = self.root / "wt-root"
        wt_root.mkdir()
        clean_wt = (wt_root / "clean").resolve()
        dirty_wt = (wt_root / "dirty").resolve()
        self.run_in_project("git", "worktree", "add", "-b", "wt-clean", str(clean_wt))
        self.run_in_project("git", "worktree", "add", "-b", "wt-dirty", str(dirty_wt))
        (dirty_wt / "untracked.txt").write_text("dirty")
        old = time.time() - 2 * 86400
        for item in clean_wt.rglob("*"):
            if not item.is_symlink():
                os.utime(item, (old, old))
        os.utime(clean_wt, (old, old))
        settings = {"worktree_cleanup": {"enabled": True, "roots": [str(wt_root)]}}
        with patch.object(guard, "lsof_cwd_snapshot", return_value=b""), \
                patch.object(guard, "free_bytes", side_effect=lambda _: (
                    30 if clean_wt.exists() else 45) * guard.GIB):
            result = guard.recover(
                self.config, self.root, 40 * guard.GIB, 60 * guard.GIB, [], None, False, [], data=settings
            )
        self.assertFalse(clean_wt.exists())
        self.assertTrue(dirty_wt.exists())
        self.assertIn(f"Removed worktree {clean_wt}", result)
        self.assertIn(f"Skipped worktree {dirty_wt}: contains local changes", result)

    def test_container_prune_test_images_skips_recent_and_removes_stale(self):
        images_output = "\n".join([
            "pre-commit-integration-old-test:latest\t2 days ago",
            "pre-commit-integration-new-test:latest\t3 hours ago",
            "my-app:latest\t2 weeks ago",
        ])
        calls = []

        def fake_run_container(command, *args, **kwargs):
            calls.append(command)
            if command[1:3] == ["images", "--format"]:
                return images_output
            return ""

        with patch.object(guard, "local_container_runtime", return_value=(["docker"], None, "Docker Desktop")), \
                patch.object(guard, "check_active_work", return_value=None), \
                patch.object(guard, "container_data_root", return_value="/var/lib/docker"), \
                patch.object(guard, "container_disk_usage", return_value=""), \
                patch.object(guard, "free_bytes", return_value=30 * guard.GIB), \
                patch.object(guard, "run_container", side_effect=fake_run_container):
            failures = guard.clean_containers(
                self.root, 60 * guard.GIB,
                {"enabled": True, "runtime": "docker", "prune_test_images": True},
                time.monotonic() + 30,
            )
        self.assertEqual(failures, [])
        self.assertIn(["docker", "image", "rm", "pre-commit-integration-old-test:latest"], calls)
        self.assertFalse(any("pre-commit-integration-new-test:latest" in c for c in calls))

    def test_xcode_unused_runtimes_checks_devices_and_dry_run_before_delete(self):
        runtime_id = "11111111-1111-1111-1111-111111111111"
        busy_id = "22222222-2222-2222-2222-222222222222"
        runtimes_json = json.dumps({
            runtime_id: {
                "identifier": runtime_id,
                "runtimeIdentifier": "com.apple.CoreSimulator.SimRuntime.iOS-17-0",
                "platformIdentifier": "com.apple.platform.iphonesimulator",
                "version": "17.0",
                "sizeBytes": 4 * guard.GIB,
                "state": "Ready",
                "deletable": True,
            },
            busy_id: {
                "identifier": busy_id,
                "runtimeIdentifier": "com.apple.CoreSimulator.SimRuntime.iOS-18-0",
                "platformIdentifier": "com.apple.platform.iphonesimulator",
                "version": "18.0",
                "sizeBytes": 5 * guard.GIB,
                "state": "Ready",
                "deletable": True,
            },
        })
        devices_json = json.dumps({
            "devices": {
                "com.apple.CoreSimulator.SimRuntime.iOS-17-0": [],
                "com.apple.CoreSimulator.SimRuntime.iOS-18-0": [{"state": "Shutdown"}],
            }
        })
        calls = []

        def fake_run_local(command, *args, **kwargs):
            calls.append(command)
            if command[-2:] == ["--find", "simctl"]:
                return "/usr/bin/simctl"
            if command[-3:] == ["runtime", "list", "-j"]:
                return runtimes_json
            if command[-3:] == ["list", "devices", "-j"]:
                return devices_json
            if command[-1] == "--dry-run":
                return f"Would delete {runtime_id}"
            return ""

        with patch.object(guard.sys, "platform", "darwin"), \
                patch.object(guard.shutil, "which", return_value="/usr/bin/xcrun"), \
                patch.object(guard, "run_local", side_effect=fake_run_local), \
                patch.object(guard.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
            cleaned = guard.clean_cache("xcode-unused-runtimes", self.root.stat().st_dev, time.monotonic() + 10)
        self.assertTrue(cleaned)
        self.assertIn(["/usr/bin/xcrun", "simctl", "runtime", "delete", runtime_id, "--dry-run"], calls)
        self.assertIn(["/usr/bin/xcrun", "simctl", "runtime", "delete", runtime_id], calls)
        self.assertFalse(any(busy_id in c for c in calls if "delete" in c))

    def test_ai_desktop_caches_and_agent_storage_reporting(self):
        fake_home = (self.root / "home").resolve()
        codex_home = fake_home / ".codex"
        claude_projects = fake_home / ".claude/projects"
        claude_cache = fake_home / "Library/Application Support/Claude/Cache"
        codex_home.mkdir(parents=True)
        claude_projects.mkdir(parents=True)
        claude_cache.mkdir(parents=True)
        (claude_cache / "entry").write_text("cached")
        with patch.object(guard.sys, "platform", "darwin"), \
                patch.object(guard.Path, "home", return_value=fake_home), \
                patch.dict(os.environ, {"CODEX_HOME": str(codex_home), "CLAUDE_CONFIG_DIR": str(fake_home / ".claude")}), \
                patch.object(guard, "CACHE_SCAN_COMMANDS", {}), \
                patch.object(guard, "directory_bytes", return_value=512 * guard.MIB):
            scan_out = guard.scan_caches(time.monotonic() + 10)
        self.assertIn("codex-storage:", scan_out)
        self.assertIn("claude-projects:", scan_out)
        self.assertIn("claude-desktop:", scan_out)
        with patch.object(guard.sys, "platform", "darwin"), \
                patch.object(guard.Path, "home", return_value=fake_home), \
                patch.object(guard, "check_active_work", return_value=None):
            self.assertTrue(guard.clean_cache("claude-desktop", fake_home.stat().st_dev, time.monotonic() + 10))
            self.assertFalse((claude_cache / "entry").exists())

    def test_uv_active_check_ignores_long_lived_mcp_servers(self):
        deadline = time.monotonic() + 30
        long_lived = "\n".join([
            "/Users/me/.local/bin/uv tool uvx workspace-storage-guard@0.5.16",
            "uv run --directory /repo mcp-a2a-bridge",
        ])
        with patch.object(guard.subprocess, "run", return_value=
                          subprocess.CompletedProcess(["ps"], 0, stdout=long_lived)):
            guard.check_active_work("uv", deadline)
        with patch.object(guard.subprocess, "run", return_value=
                          subprocess.CompletedProcess(["ps"], 0, stdout="/Users/me/.local/bin/uv sync")):
            with self.assertRaisesRegex(guard.GuardError, "Active uv work is running"):
                guard.check_active_work("uv", deadline)

    def test_format_cache_error_extracts_homebrew_permission_hint(self):
        stderr = (
            "Warning: Calling `postflight` is deprecated!\n"
            "  /opt/homebrew/Library/Taps/example/tap/Casks/foo.rb:43\n\n"
            "Error: Could not cleanup old kegs! Fix your permissions on:\n"
            "  /opt/homebrew/Cellar/python@3.14/3.14.3_1\n"
        )
        formatted = guard.format_cache_error("homebrew", stderr)
        self.assertTrue(formatted.startswith("Error: Could not cleanup old kegs!"))
        self.assertNotIn("postflight", formatted)
        self.assertIn("sudo chown -R", formatted)

    def test_scan_caches_reports_copilot_litellm_asdf_and_self_cache(self):
        fake_home = (self.root / "home-extra").resolve()
        (fake_home / ".copilot/session-state").mkdir(parents=True)
        (fake_home / ".config/litellm/app/backups").mkdir(parents=True)
        (fake_home / ".asdf/installs/golang/1.26.4/packages/pkg/mod").mkdir(parents=True)
        (fake_home / "Library/Caches/workspace-storage-guard").mkdir(parents=True)
        with patch.object(guard.sys, "platform", "darwin"), \
                patch.object(guard.Path, "home", return_value=fake_home), \
                patch.dict(os.environ, {"COPILOT_HOME": str(fake_home / ".copilot")}), \
                patch.object(guard, "CACHE_SCAN_COMMANDS", {}), \
                patch.object(guard, "directory_bytes", return_value=128 * guard.MIB):
            scan_out = guard.scan_caches(time.monotonic() + 10)
        for label in ("copilot-sessions:", "litellm-backups:", "asdf-go-mod-caches:", "wsg-self-cache:"):
            self.assertIn(label, scan_out)

    def test_suggest_config_finds_nested_repos_and_excludes_existing(self):
        nested = self.root / "team/nested-web"
        nested.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=nested, check=True)
        (nested / ".gitignore").write_text("node_modules/\n.next/\n")
        (nested / "node_modules").mkdir()
        (nested / ".next").mkdir()
        result = json.loads(guard.suggest_config(
            self.root,
            existing_projects=["example"],
            existing_generated=["team/nested-web/node_modules"],
            deadline=time.monotonic() + 10,
        ))
        self.assertNotIn("example", result["cargo_projects"])
        self.assertNotIn("team/nested-web/node_modules", result["disposable_paths"])
        self.assertIn("team/nested-web/.next", result["disposable_paths"])

    def test_worktree_force_idle_days_removes_old_dirty_and_skips_recent_dirty(self):
        wt_root = self.root / "wt-force"
        wt_root.mkdir()
        old_dirty = (wt_root / "old-dirty").resolve()
        new_dirty = (wt_root / "new-dirty").resolve()
        self.run_in_project("git", "worktree", "add", "-b", "wt-old-dirty", str(old_dirty))
        self.run_in_project("git", "worktree", "add", "-b", "wt-new-dirty", str(new_dirty))
        (old_dirty / "untracked.txt").write_text("stale")
        (new_dirty / "untracked.txt").write_text("fresh")
        old = time.time() - 10 * 86400
        for item in old_dirty.rglob("*"):
            if not item.is_symlink():
                os.utime(item, (old, old))
        os.utime(old_dirty, (old, old))
        settings = {"worktree_cleanup": {"enabled": True, "roots": [str(wt_root)], "force_idle_days": 7}}
        with patch.object(guard, "lsof_cwd_snapshot", return_value=b""), \
                patch.object(guard, "free_bytes", side_effect=lambda _: (
                    30 if old_dirty.exists() else 45) * guard.GIB):
            result = guard.recover(
                self.config, self.root, 40 * guard.GIB, 60 * guard.GIB, [], None, False, [], data=settings
            )
        self.assertFalse(old_dirty.exists())
        self.assertTrue(new_dirty.exists())
        self.assertIn(f"Removed worktree {old_dirty}", result)
        self.assertIn(f"Skipped worktree {new_dirty}: modified in the past 7 days", result)


if __name__ == "__main__":
    unittest.main()
