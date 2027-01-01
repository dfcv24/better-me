"""Unit tests for Brain release-check proxy, Edge manual update fallback, and Local UI update/i18n endpoints."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile

from better_me.brain_api import BrainAPIServer, BrainAPIService
from better_me.config import Config
from better_me.workspace import Workspace
from better_me_edge import __version__ as EDGE_VERSION
from better_me_edge.client import BrainClient, BrainClientError
from better_me_edge.config import EdgeConfig
from better_me_edge.local_ui import EdgeLocalUIServer
from better_me_edge.runner import EdgeRunner
from better_me_edge.updater import (
    RuntimeUpdateError,
    install_verified_runtime,
    read_active_runtime,
)
from better_me_protocol.releases import (
    _parse_tag_from_release_location,
    is_newer_version,
    is_safe_release_url,
    normalize_github_release,
)


_SAMPLE_GH_RELEASE = {
    "tag_name": "v9.9.9",
    "html_url": "https://github.com/dfcv24/better-me/releases/tag/v9.9.9",
    "published_at": "2027-01-02T00:00:00Z",
    "body": "What's new:\n- Manual updates\n- Language switcher",
    "assets": [
        {
            "name": "BetterMe-Edge-android.apk",
            "browser_download_url": "https://github.com/dfcv24/better-me/releases/download/v9.9.9/BetterMe-Edge-android.apk",
            "size": 1234567,
        },
        {
            "name": "BetterMe-Edge-macos.dmg",
            "browser_download_url": "https://github.com/dfcv24/better-me/releases/download/v9.9.9/BetterMe-Edge-macos.dmg",
            "size": 2345678,
        },
        {
            "name": "BetterMe-Edge-windows-x64.zip",
            "browser_download_url": "https://github.com/dfcv24/better-me/releases/download/v9.9.9/BetterMe-Edge-windows-x64.zip",
            "size": 3456789,
        },
        {
            "name": "BetterMe-Edge-runtime.zip",
            "browser_download_url": "https://github.com/dfcv24/better-me/releases/download/v9.9.9/BetterMe-Edge-runtime.zip",
            "size": 98765,
        },
        {
            "name": "BetterMe-Edge-runtime.sha256",
            "browser_download_url": "https://github.com/dfcv24/better-me/releases/download/v9.9.9/BetterMe-Edge-runtime.sha256",
            "size": 90,
        },
        {
            "name": "evil.apk",
            "browser_download_url": "https://evil.example.com/evil.apk",
            "size": 100,
        },
    ],
}


def _make_fake_runtime_zip(version: str = "9.9.9", *, min_shell_version: int = 1, extra_entries: dict[str, bytes] | None = None) -> tuple[bytes, str]:
    buf = io.BytesIO()
    manifest = {"version": version, "protocol_version": 1, "min_shell_version": min_shell_version}
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("runtime_manifest.json", json.dumps(manifest))
        zf.writestr("better_me_edge/__init__.py", f'__version__ = "{version}"\n')
        zf.writestr("better_me_edge/cli.py", "def main():\n    return 0\n")
        zf.writestr("better_me_protocol/__init__.py", "__all__ = []\n")
        for k, v in (extra_entries or {}).items():
            zf.writestr(k, v)
    data = buf.getvalue()
    digest = hashlib.sha256(data).hexdigest()
    return data, f"{digest}  BetterMe-Edge-runtime.zip\n"


class ReleaseHelperTests(unittest.TestCase):
    def test_semver_comparison(self) -> None:
        self.assertTrue(is_newer_version("v0.4.5", "0.4.4"))
        self.assertTrue(is_newer_version("0.5.0", "0.4.9"))
        self.assertTrue(is_newer_version("1.0.0", "0.99.99"))
        self.assertTrue(is_newer_version("0.4.5", "0.4.5-rc1"))
        self.assertFalse(is_newer_version("0.4.4", "0.4.4"))
        self.assertFalse(is_newer_version("v0.4.3", "0.4.4"))
        self.assertFalse(is_newer_version("0.4.5-rc1", "0.4.5"))

    def test_safe_release_url_allowlist(self) -> None:
        self.assertTrue(is_safe_release_url("https://github.com/dfcv24/better-me/releases/tag/v0.4.5"))
        self.assertTrue(is_safe_release_url("https://objects.githubusercontent.com/some/file.apk"))
        self.assertTrue(is_safe_release_url("https://release-assets.githubusercontent.com/some/file.dmg"))
        self.assertFalse(is_safe_release_url("http://github.com/dfcv24/better-me/releases/tag/v0.4.5"))
        self.assertFalse(is_safe_release_url("https://evil.github.com.attacker.com/file.apk"))
        self.assertFalse(is_safe_release_url("javascript:alert(1)"))
        self.assertFalse(is_safe_release_url(""))

    def test_normalize_release_filters_unsafe_assets(self) -> None:
        norm = normalize_github_release(_SAMPLE_GH_RELEASE)
        self.assertEqual(norm["tag_name"], "v9.9.9")
        self.assertEqual(norm["version"], "9.9.9")
        self.assertIn("android", norm["assets"])
        self.assertIn("macos", norm["assets"])
        self.assertIn("windows", norm["assets"])
        self.assertEqual(norm["assets"]["android"]["name"], "BetterMe-Edge-android.apk")

        unsafe_only = normalize_github_release(
            {
                "tag_name": "v9.9.9",
                "html_url": "http://evil.example.com/tag",
                "assets": [{"name": "bad.apk", "browser_download_url": "https://evil.example.com/bad.apk"}],
            }
        )
        self.assertEqual(unsafe_only["html_url"], "")
        self.assertEqual(unsafe_only["assets"], {})

    def test_parse_tag_from_release_redirect_location(self) -> None:
        parsed = _parse_tag_from_release_location(
            "dfcv24/better-me",
            "https://github.com/dfcv24/better-me/releases/tag/v0.4.5",
        )
        self.assertEqual(parsed["tag_name"], "v0.4.5")
        self.assertEqual(parsed["version"], "0.4.5")
        self.assertEqual(parsed["html_url"], "https://github.com/dfcv24/better-me/releases/tag/v0.4.5")
        self.assertEqual(
            parsed["assets"]["android"]["url"],
            "https://github.com/dfcv24/better-me/releases/download/v0.4.5/BetterMe-Edge-android.apk",
        )
        self.assertEqual(
            parsed["assets"]["macos"]["url"],
            "https://github.com/dfcv24/better-me/releases/download/v0.4.5/BetterMe-Edge-macos.dmg",
        )
        with self.assertRaises(ValueError):
            _parse_tag_from_release_location("dfcv24/better-me", "https://evil.example.com/dfcv24/better-me/releases/tag/v0.4.5")


class BrainProxyAndEdgeUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.ws = Workspace(self.root / "workspace")
        self.ws.init()
        self.cfg = Config(workspace_dir=self.ws.root, provider="mock", model="mock")
        self.fetch_calls = 0
        self.should_fail_fetch = False

        def _fake_fetcher() -> dict:
            self.fetch_calls += 1
            if self.should_fail_fetch:
                raise RuntimeError("simulated github timeout")
            return normalize_github_release(_SAMPLE_GH_RELEASE)

        self.svc = BrainAPIService(
            self.ws,
            self.cfg,
            release_fetcher=_fake_fetcher,
            runtime_bundle_fetcher=lambda tag: _make_fake_runtime_zip(tag.lstrip("vV")),
        )
        self.server = BrainAPIServer(self.svc, host="127.0.0.1", port=0)
        host, port = self.server.start()
        self.brain_url = f"http://{host}:{port}"

        self.edge_cfg = EdgeConfig.load(self.root / "edge")
        self.edge_cfg.save()
        self.client = BrainClient(self.edge_cfg)

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def _pair_edge(self) -> None:
        pair_info = self.svc.registry.create_pair_code(ttl_seconds=300)
        code = pair_info["pair_code"]
        self.client.pair(brain_url=self.brain_url, pair_code=code)

    def test_brain_release_proxy_requires_auth(self) -> None:
        req = urllib.request.Request(f"{self.brain_url}/v1/edge/latest-release", method="GET")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 401)

    def test_edge_direct_github_then_brain_proxy_fallback_and_cache(self) -> None:
        # 1. Direct GitHub succeeds -> uses direct source without calling Brain
        res_direct = self.client.check_for_updates(
            github_fetcher=lambda: normalize_github_release(_SAMPLE_GH_RELEASE)
        )
        self.assertTrue(res_direct["ok"])
        self.assertEqual(res_direct["source"], "github")
        self.assertTrue(res_direct["has_update"])
        self.assertEqual(res_direct["current_version"], EDGE_VERSION)
        self.assertEqual(self.fetch_calls, 0)

        # 2. Unpaired + direct GitHub fails -> raises BrainClientError
        def _boom() -> dict:
            raise TimeoutError("direct github blocked")

        with self.assertRaises(BrainClientError):
            self.client.check_for_updates(github_fetcher=_boom)

        # 3. Pair Edge -> direct GitHub fails -> transparently falls back to Brain proxy
        self._pair_edge()
        res_proxy = self.client.check_for_updates(github_fetcher=_boom)
        self.assertTrue(res_proxy["ok"])
        self.assertEqual(res_proxy["source"], "brain_proxy")
        self.assertEqual(res_proxy["latest_version"], "9.9.9")
        self.assertTrue(res_proxy["has_update"])
        self.assertEqual(self.fetch_calls, 1)

        # 4. Second check hits Brain's 5-min TTL cache (fetch_calls stays 1)
        res_cached = self.client.check_for_updates(github_fetcher=_boom)
        self.assertTrue(res_cached["ok"])
        self.assertEqual(res_cached["source"], "brain_proxy")
        self.assertEqual(self.fetch_calls, 1)

    def test_local_ui_status_and_check_update_endpoint(self) -> None:
        self._pair_edge()
        runner = EdgeRunner(self.edge_cfg)
        orig_check = runner.client.check_for_updates
        runner.client.check_for_updates = lambda *, force_refresh=False: orig_check(  # type: ignore[method-assign]
            force_refresh=force_refresh,
            github_fetcher=lambda: (_ for _ in ()).throw(TimeoutError("blocked")),
        )
        ui = EdgeLocalUIServer(runner, port=0)
        host, port = ui.start()
        try:
            with urllib.request.urlopen(f"http://{host}:{port}/api/status", timeout=5) as resp:
                status_data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(status_data["edge_version"], EDGE_VERSION)

            with urllib.request.urlopen(f"http://{host}:{port}/api/check-update", timeout=5) as resp:
                upd_data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(upd_data["ok"])
            self.assertEqual(upd_data["source"], "brain_proxy")
            self.assertEqual(upd_data["latest_version"], "9.9.9")
            self.assertTrue(upd_data["has_update"])
            self.assertTrue(upd_data["can_hot_update"])
        finally:
            ui.stop()

    def test_runtime_hot_update_sha256_security_and_install(self) -> None:
        zip_bytes, sha_text = _make_fake_runtime_zip("9.9.9")
        # 1. Wrong SHA-256 rejected
        with self.assertRaises(RuntimeUpdateError):
            install_verified_runtime(
                self.edge_cfg.edge_home,
                version="9.9.9",
                zip_bytes=zip_bytes,
                expected_sha256="0" * 64,
            )
        self.assertIsNone(read_active_runtime(self.edge_cfg.edge_home))

        # 2. Zip-slip entry rejected
        evil_zip, evil_sha = _make_fake_runtime_zip("9.9.9", extra_entries={"../escape.py": b"x=1"})
        with self.assertRaises(RuntimeUpdateError):
            install_verified_runtime(
                self.edge_cfg.edge_home,
                version="9.9.9",
                zip_bytes=evil_zip,
                expected_sha256=evil_sha,
            )

        # 3. Higher min_shell_version rejected
        shell_zip, shell_sha = _make_fake_runtime_zip("9.9.9", min_shell_version=99)
        with self.assertRaises(RuntimeUpdateError):
            install_verified_runtime(
                self.edge_cfg.edge_home,
                version="9.9.9",
                zip_bytes=shell_zip,
                expected_sha256=shell_sha,
            )

        # 4. Valid bundle verified, self-tested, and activated atomically
        installed = install_verified_runtime(
            self.edge_cfg.edge_home,
            version="9.9.9",
            zip_bytes=zip_bytes,
            expected_sha256=sha_text,
        )
        self.assertEqual(installed["version"], "9.9.9")
        active = read_active_runtime(self.edge_cfg.edge_home)
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active["version"], "9.9.9")

    def test_brain_runtime_proxy_fallback_and_local_ui_apply_update(self) -> None:
        # Unauthenticated runtime bundle request -> 401
        req = urllib.request.Request(f"{self.brain_url}/v1/edge/runtime-bundle?tag=v9.9.9", method="GET")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 401)

        self._pair_edge()
        restarted = threading.Event()
        runner = EdgeRunner(self.edge_cfg)
        orig_apply = runner.client.apply_runtime_update
        runner.client.apply_runtime_update = lambda *, force_refresh=True: orig_apply(  # type: ignore[method-assign]
            force_refresh=force_refresh,
            github_fetcher=lambda: (_ for _ in ()).throw(TimeoutError("blocked")),
            direct_downloader=lambda _u, _l: (_ for _ in ()).throw(TimeoutError("blocked")),
        )
        ui = EdgeLocalUIServer(runner, port=0, on_restart_requested=restarted.set)
        host, port = ui.start()
        try:
            post_req = urllib.request.Request(
                f"http://{host}:{port}/api/apply-update",
                data=b'{"force_refresh": true}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(post_req, timeout=10) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertTrue(body["updated"])
            self.assertEqual(body["version"], "9.9.9")
            self.assertEqual(body["source"], "brain_proxy")
            self.assertTrue(body["restarting"])
            self.assertTrue(restarted.wait(timeout=2.0))
            active = read_active_runtime(self.edge_cfg.edge_home)
            self.assertIsNotNone(active)
            assert active is not None
            self.assertEqual(active["version"], "9.9.9")
        finally:
            ui.stop()


if __name__ == "__main__":
    unittest.main()
