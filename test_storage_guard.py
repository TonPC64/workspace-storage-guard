import contextlib
import io
import json
import os
from pathlib import Path
import shutil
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
        for client in ("claude", "codex", "hermes", "copilot"):
            with self.subTest(client=client), contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                code = guard.reply("hook", client, True, "Low space")
                if client == "copilot":
                    self.assertEqual(code, 0)
                    self.assertEqual(json.loads(out.getvalue())["permissionDecision"], "deny")
                else:
                    self.assertEqual(code, 2)
                    self.assertEqual(err.getvalue().strip(), "Low space")

    def test_hooks_let_storage_tools_run_when_guard_would_block(self):
        for client, key, prefix in (
            ("claude", "tool_name", "mcp__workspace-storage-guard__"),
            ("codex", "tool_name", "mcp__workspace-storage-guard__"),
            ("copilot", "toolName", "workspace-storage-guard-"),
            ("hermes", "tool_name", "mcp__workspace_storage_guard__"),
        ):
            with self.subTest(client=client):
                command = [sys.executable, str(Path(guard.__file__).resolve()),
                           "--config", str(self.config), "hook", client]
                for tool in ("storage_status", "scan_storage", "restore_storage"):
                    reply = subprocess.run(command, input=json.dumps({key: prefix + tool}),
                                           text=True, capture_output=True, check=True)
                    self.assertEqual((reply.stdout, reply.stderr), ("", ""))
                reply = subprocess.run(command, input=json.dumps({key: prefix + "other_tool"}),
                                       text=True, capture_output=True)
                if client == "copilot":
                    self.assertEqual(json.loads(reply.stdout)["permissionDecision"], "deny")
                else:
                    self.assertEqual(reply.returncode, 2)


if __name__ == "__main__":
    unittest.main()
