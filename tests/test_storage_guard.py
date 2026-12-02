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

    def test_invalid_config_does_not_deny_tool_calls(self):
        for client in ("claude", "codex", "hermes", "copilot"):
            command = [sys.executable, str(Path(guard.__file__).resolve()),
                       "--config", str(self.config), "hook", client]
            result = subprocess.run(command, input="{}", text=True, capture_output=True, check=True)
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
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0][-1], "background")
        self.assertTrue(start.call_args.kwargs["start_new_session"])
        free.assert_called_once_with(self.root)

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
                guard.notify_background(self.config, self.root, 2 * guard.GIB, data)
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[0][0], "notify-send")
        self.assertIn("1.0 GiB free", notify.call_args.args[0][-1])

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

    def test_missing_cache_tool_is_skipped(self):
        with patch.object(guard.shutil, "which", return_value=None), \
                patch.object(guard, "run_local") as run:
            guard.clean_cache("npm", self.root.stat().st_dev, time.monotonic() + 30)
        run.assert_not_called()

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
                    patch.object(guard, "run_local", side_effect=["colima-dev", f"unix://{socket_path}"]):
                _, vm, runtime = guard.local_docker(time.monotonic() + 30)
            self.assertEqual(vm, ["/bin/colima", "--profile", "dev", "ssh", "--"])
            self.assertEqual(runtime, "Colima")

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
        with patch.object(guard.shutil, "which", return_value="/bin/kiri"), \
                patch.object(guard, "run_local", return_value="Taken on macOS   3.0 GB\n") as run:
            result = guard.container_status((["docker"], [], "Kiri"), "docker", time.monotonic() + 30)
        self.assertEqual(run.call_args.args[0], ["/bin/kiri", "storage", "status"])
        self.assertIn("Taken on macOS   3.0 GB", result)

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

    def test_container_cleanup_skips_prune_if_vm_is_read_only(self):
        runtime = (["docker"], ["rdctl", "shell"], "Rancher Desktop")
        with patch.object(guard, "local_docker", return_value=runtime), \
                patch.object(guard, "container_data_root", return_value="/var/lib/docker"), \
                patch.object(guard, "vm_mount", return_value=("/mnt/data", True, False)), \
                patch.object(guard, "run_local") as run:
            result = guard.clean_containers(self.root, 3 * guard.GIB, {}, time.monotonic() + 30)
        run.assert_not_called()
        self.assertIn("read-only", result[0])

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


if __name__ == "__main__":
    unittest.main()
