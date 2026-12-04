from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from storage_guard import GIB, free_bytes


@unittest.skipUnless(find_spec("mcp_types") and shutil.which("lsof"), "MCP requirements and lsof required")
class StorageGuardMCPTest(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_tools_use_the_configured_workspace(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            if free_bytes(workspace) < GIB:
                self.skipTest("Test needs 1 GiB free on the temporary volume")
            subprocess.run(["git", "init", "-q", str(workspace)], check=True)
            (workspace / ".gitignore").write_text("/.cache/\n")
            cache = workspace / ".cache"
            cache.mkdir()
            nested = workspace / "scan-parent" / "scan-child"
            nested.mkdir(parents=True)
            old = time.time() - 2 * 86400
            os.utime(cache, (old, old))
            config = workspace / "config.json"
            config.write_text(json.dumps({
                "workspace": str(workspace), "min_free_gib": 1, "target_free_gib": 1,
                "disposable_paths": [".cache"],
            }))
            binaries = workspace / "bin"
            binaries.mkdir()
            for name in ("git", "du", "lsof", "find", "pgrep"):
                executable = shutil.which(name)
                if executable:
                    (binaries / name).symlink_to(executable)
            cargo_home = workspace / "cargo"
            registry = cargo_home / "registry"
            registry.mkdir(parents=True)
            (registry / "cached").write_text("fixture")
            server = StdioServerParameters(command=sys.executable, args=[
                str(Path(__file__).resolve().parents[1] / "mcp_server.py"), "--config", str(config),
            ], cwd=str(workspace), env={
                **os.environ, "HOME": str(workspace), "PATH": str(binaries), "CARGO_HOME": str(cargo_home),
            })
            async with stdio_client(server) as (read, write), ClientSession(read, write, 20) as session:
                await session.initialize()
                tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                self.assertEqual(set(tools), {"storage_status", "scan_storage", "scan_caches", "restore_storage"})
                self.assertTrue(tools["storage_status"].annotations.read_only_hint)
                self.assertTrue(tools["scan_storage"].annotations.read_only_hint)
                self.assertTrue(tools["scan_caches"].annotations.read_only_hint)
                self.assertTrue(tools["restore_storage"].annotations.destructive_hint)

                status = await session.call_tool("storage_status")
                self.assertFalse(status.is_error)
                self.assertIn("Cleanup starts below 1 GiB", status.content[0].text)
                scan = await session.call_tool("scan_storage")
                self.assertFalse(scan.is_error)
                self.assertIn(str(cache), scan.content[0].text)
                self.assertIn(str(nested), scan.content[0].text)
                shallow = await session.call_tool("scan_storage", {"depth": 1})
                self.assertFalse(shallow.is_error)
                self.assertIn(str(nested.parent), shallow.content[0].text)
                self.assertNotIn(str(nested), shallow.content[0].text)
                caches = await session.call_tool("scan_caches")
                self.assertFalse(caches.is_error, caches.content[0].text)
                self.assertIn("cargo-registry:", caches.content[0].text)
                self.assertIn(str(registry), caches.content[0].text)
                self.assertTrue((registry / "cached").exists())
                self.assertTrue((await session.call_tool("scan_caches", {"path": "/"})).is_error)
                for depth in (-1, True, "2", None):
                    self.assertTrue((await session.call_tool("scan_storage", {"depth": depth})).is_error)
                for args in ({"force": "true"}, {"dry_run": "true"}, {"force": True, "path": "/"}):
                    self.assertTrue((await session.call_tool("restore_storage", args)).is_error)
                    self.assertTrue(cache.exists())
                self.assertTrue((await session.call_tool("storage_status", {"dry_run": True})).is_error)

                preview = await session.call_tool("restore_storage", {"dry_run": True})
                self.assertFalse(preview.is_error, preview.content[0].text)
                self.assertIn("Dry run (no files deleted)", preview.content[0].text)
                self.assertIn("Would clean .cache", preview.content[0].text)
                self.assertTrue(cache.exists())

                skipped = await session.call_tool("restore_storage")
                self.assertFalse(skipped.is_error)
                self.assertIn("Cleanup skipped", skipped.content[0].text)
                self.assertTrue(cache.exists())
                restored = await session.call_tool("restore_storage", {"force": True})
                self.assertFalse(restored.is_error)
                self.assertIn("Cleaned .cache", restored.content[0].text)
                self.assertFalse(cache.exists(), restored.content[0].text)

                config.unlink()
                self.assertTrue((await session.call_tool("storage_status")).is_error)
