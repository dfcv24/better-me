"""SHA-256 verified, atomic runtime hot-updater for Better Me Edge (macOS, Windows, Linux).

Allows desktop users to upgrade Better Me Edge in-place with a single click without replacing
`/Applications/Better Me Edge.app` (preserving macOS TCC Full Disk Access & avoiding Gatekeeper prompts)
or re-running the Windows installer.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable
import urllib.error
import urllib.request
import zipfile

from better_me_protocol.releases import is_newer_version, is_safe_release_url

MAX_RUNTIME_ZIP_BYTES = 5 * 1024 * 1024  # 5 MiB compressed
MAX_RUNTIME_UNPACKED_BYTES = 15 * 1024 * 1024  # 15 MiB uncompressed
MAX_SHA256_BYTES = 4096
CURRENT_SHELL_VERSION = 2
EXIT_CODE_RESTART = 42

_SHA256_RE = re.compile(r"\b([0-9a-fA-F]{64})\b")
_SAFE_VER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_ALLOWED_ROOT_PREFIXES = ("better_me_edge/", "better_me_protocol/")


class RuntimeUpdateError(RuntimeError):
    """Raised when downloading, verifying, or installing a runtime update fails."""


def runtime_root_dir(edge_home: Path) -> Path:
    return Path(edge_home).expanduser().resolve() / "runtime"


def active_pointer_path(edge_home: Path) -> Path:
    return runtime_root_dir(edge_home) / "active.json"


def read_active_runtime(edge_home: Path) -> dict[str, Any] | None:
    ptr = active_pointer_path(edge_home)
    if not ptr.is_file():
        return None
    try:
        data = json.loads(ptr.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        ver = str(data.get("version") or "").strip()
        rpath = Path(str(data.get("path") or "")).expanduser()
        if not ver or not rpath.is_dir():
            return None
        if not (rpath / "better_me_edge" / "__init__.py").is_file():
            return None
        return {"version": ver, "path": str(rpath), "sha256": str(data.get("sha256") or "")}
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def clear_active_runtime(edge_home: Path) -> None:
    ptr = active_pointer_path(edge_home)
    try:
        if ptr.exists():
            ptr.unlink()
    except OSError:
        pass


def _parse_sha256_text(raw_text: str) -> str:
    m = _SHA256_RE.search(raw_text or "")
    if not m:
        raise RuntimeUpdateError("SHA-256 checksum file does not contain a valid 64-hex digest")
    return m.group(1).lower()


def _download_bounded(url: str, *, max_bytes: int, timeout_sec: float = 20.0) -> bytes:
    if not is_safe_release_url(url):
        raise RuntimeUpdateError(f"Refused unsafe release download URL: {url!r}")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "better-me-updater/1"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = resp.read(65536)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                raise RuntimeUpdateError(f"Downloaded payload exceeds safety limit ({max_bytes} bytes)")
            chunks.append(buf)
        return b"".join(chunks)


def _safe_extract_runtime_zip(zip_bytes: bytes, dest_dir: Path) -> dict[str, Any]:
    dest_resolved = dest_dir.resolve()
    total_unpacked = 0
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise RuntimeUpdateError(f"Corrupt runtime archive: {exc}") from exc

    with zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.endswith("/"):
                continue
            if name.startswith("/") or ".." in Path(name).parts:
                raise RuntimeUpdateError(f"Unsafe archive entry path: {name!r}")
            if name != "runtime_manifest.json" and not name.startswith(_ALLOWED_ROOT_PREFIXES):
                raise RuntimeUpdateError(f"Unexpected archive entry outside edge packages: {name!r}")
            # Reject symlinks in zip
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise RuntimeUpdateError(f"Symlinks are forbidden in runtime archive: {name!r}")

            data = zf.read(info)
            total_unpacked += len(data)
            if total_unpacked > MAX_RUNTIME_UNPACKED_BYTES:
                raise RuntimeUpdateError("Unpacked runtime archive exceeds safety size limit")

            target = (dest_resolved / name).resolve()
            if not target.is_relative_to(dest_resolved):
                raise RuntimeUpdateError(f"Archive path escapes destination: {name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    manifest_path = dest_resolved / "runtime_manifest.json"
    if not manifest_path.is_file():
        raise RuntimeUpdateError("Runtime archive missing runtime_manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeUpdateError(f"Invalid runtime_manifest.json: {exc}") from exc
    if not isinstance(manifest, dict) or not str(manifest.get("version") or "").strip():
        raise RuntimeUpdateError("runtime_manifest.json missing version")

    min_shell = int(manifest.get("min_shell_version") or 1)
    if min_shell > CURRENT_SHELL_VERSION:
        raise RuntimeUpdateError(
            f"This release requires a newer app shell (min_shell_version={min_shell} > {CURRENT_SHELL_VERSION}). "
            "Please download the full installer."
        )

    for req_file in (
        dest_resolved / "better_me_edge" / "__init__.py",
        dest_resolved / "better_me_edge" / "cli.py",
        dest_resolved / "better_me_protocol" / "__init__.py",
    ):
        if not req_file.is_file():
            raise RuntimeUpdateError(f"Runtime archive missing required module: {req_file.name}")

    return manifest


def _self_test_runtime(stage_dir: Path, expected_version: str) -> None:
    """Compile all extracted Python files and (when non-frozen) run an isolated import smoke test."""
    for py_file in sorted(stage_dir.rglob("*.py")):
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            raise RuntimeUpdateError(f"Syntax error in runtime module {py_file.name}: {exc}") from exc

    if not getattr(sys, "frozen", False):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(stage_dir)
        res = subprocess.run(
            [
                sys.executable,
                "-c",
                "import better_me_edge, better_me_protocol; print(better_me_edge.__version__)",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()[:300]
            raise RuntimeUpdateError(f"Runtime import self-test failed: {err}")
        reported = (res.stdout or "").strip().splitlines()[-1].strip() if res.stdout else ""
        if expected_version and reported and reported != expected_version:
            raise RuntimeUpdateError(
                f"Runtime version mismatch: manifest={expected_version!r}, module={reported!r}"
            )


def _prune_old_runtimes(versions_dir: Path, *, keep_versions: set[str]) -> None:
    if not versions_dir.is_dir():
        return
    for entry in versions_dir.iterdir():
        if entry.name in keep_versions:
            continue
        try:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            pass


def install_verified_runtime(
    edge_home: Path,
    *,
    version: str,
    zip_bytes: bytes,
    expected_sha256: str,
) -> dict[str, Any]:
    """Verify SHA-256, safely unpack, self-test, and atomically activate a runtime bundle."""
    clean_ver = (version or "").strip().lstrip("vV")
    if not clean_ver or not _SAFE_VER_RE.match(clean_ver):
        raise RuntimeUpdateError(f"Invalid target version: {version!r}")

    expected = _parse_sha256_text(expected_sha256)
    actual = hashlib.sha256(zip_bytes).hexdigest().lower()
    if not hmac.compare_digest(actual, expected):
        raise RuntimeUpdateError(f"SHA-256 verification failed (expected {expected[:12]}…, got {actual[:12]}…)")

    rroot = runtime_root_dir(edge_home)
    versions_dir = rroot / "versions"
    versions_dir.mkdir(parents=True, exist_ok=True)

    prev_active = read_active_runtime(edge_home)
    prev_ver = str(prev_active.get("version") or "") if prev_active else ""

    stage_tmp = Path(tempfile.mkdtemp(prefix=f"stage-{clean_ver}-", dir=str(rroot)))
    try:
        manifest = _safe_extract_runtime_zip(zip_bytes, stage_tmp)
        manifest_ver = str(manifest.get("version") or "").strip().lstrip("vV")
        if manifest_ver != clean_ver:
            raise RuntimeUpdateError(
                f"Runtime version mismatch: expected {clean_ver!r}, archive contains {manifest_ver!r}"
            )
        _self_test_runtime(stage_tmp, clean_ver)

        target_dir = versions_dir / clean_ver
        if target_dir.exists():
            shutil.rmtree(target_dir)
        os.replace(stage_tmp, target_dir)
    except Exception:
        shutil.rmtree(stage_tmp, ignore_errors=True)
        raise

    pointer_data = {
        "version": clean_ver,
        "path": str(target_dir),
        "sha256": actual,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    ptr = active_pointer_path(edge_home)
    ptr_tmp = ptr.with_suffix(".json.tmp")
    ptr_tmp.write_text(json.dumps(pointer_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(ptr_tmp, ptr)

    keep = {clean_ver}
    if prev_ver:
        keep.add(prev_ver)
    _prune_old_runtimes(versions_dir, keep_versions=keep)
    return pointer_data


def fetch_and_install_runtime_update(
    edge_home: Path,
    *,
    current_version: str,
    release_info: dict[str, Any],
    proxy_downloader: Callable[[str], tuple[bytes, str]] | None = None,
    direct_downloader: Callable[[str, int], bytes] | None = None,
) -> dict[str, Any]:
    """Download BetterMe-Edge-runtime.zip + .sha256 (direct GitHub, fallback to Brain proxy) and install it."""
    latest_version = str(release_info.get("latest_version") or "").strip().lstrip("vV")
    tag_name = str(release_info.get("tag_name") or (f"v{latest_version}" if latest_version else "")).strip()
    if not latest_version or not is_newer_version(latest_version, current_version):
        return {
            "ok": True,
            "updated": False,
            "current_version": current_version,
            "latest_version": latest_version or current_version,
            "message": "Already up to date",
        }

    runtime_asset = release_info.get("runtime_asset") if isinstance(release_info.get("runtime_asset"), dict) else {}
    sha_asset = (
        release_info.get("runtime_sha256_asset") if isinstance(release_info.get("runtime_sha256_asset"), dict) else {}
    )
    zip_url = str(runtime_asset.get("url") or "").strip()
    sha_url = str(sha_asset.get("url") or "").strip()

    dl_fn = direct_downloader or (lambda url, limit: _download_bounded(url, max_bytes=limit))
    zip_bytes: bytes | None = None
    sha_text: str | None = None
    download_source = "github"
    direct_err = ""

    if zip_url and sha_url:
        try:
            sha_raw = dl_fn(sha_url, MAX_SHA256_BYTES)
            sha_text = sha_raw.decode("utf-8", errors="replace")
            zip_bytes = dl_fn(zip_url, MAX_RUNTIME_ZIP_BYTES)
        except Exception as exc:  # noqa: BLE001
            direct_err = str(exc)
            zip_bytes = None
            sha_text = None

    if (zip_bytes is None or sha_text is None) and proxy_downloader is not None and tag_name:
        try:
            zip_bytes, sha_text = proxy_downloader(tag_name)
            download_source = "brain_proxy"
        except Exception as proxy_exc:  # noqa: BLE001
            if direct_err:
                raise RuntimeUpdateError(
                    f"Direct GitHub download failed ({direct_err}); Brain proxy fallback failed ({proxy_exc})"
                ) from proxy_exc
            raise RuntimeUpdateError(f"Brain proxy runtime download failed: {proxy_exc}") from proxy_exc

    if zip_bytes is None or sha_text is None:
        raise RuntimeUpdateError(
            direct_err or "Release does not include BetterMe-Edge-runtime.zip / .sha256"
        )

    installed = install_verified_runtime(
        edge_home,
        version=latest_version,
        zip_bytes=zip_bytes,
        expected_sha256=sha_text,
    )
    return {
        "ok": True,
        "updated": True,
        "previous_version": current_version,
        "version": installed["version"],
        "sha256": installed["sha256"],
        "source": download_source,
        "restart_required": True,
    }
