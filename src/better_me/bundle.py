"""Secure workspace migration bundle (.bm-bundle / ZIP) export & import with Zip-Slip protection."""

from __future__ import annotations

import io
import json
from pathlib import Path
import stat
from typing import Any
import zipfile

from better_me.workspace import Workspace, utc_now_iso


BUNDLE_FORMAT_VERSION = 1
_MAX_BUNDLE_EXPANDED_BYTES = 512 * 1024 * 1024  # 512 MiB zip-bomb cap
_MAX_BUNDLE_FILES = 50_000

_EXPORT_INCLUDE_FILES = ("identity.md", "threads.md")
_EXPORT_INCLUDE_DIRS = ("memory", "archive", "outputs", "outbox", "inbox", "telemetry")
_EXPORT_SAFE_STATE_FILES = (
    ".state/feishu_tokens.json",
    ".state/edge_identities.json",
    ".state/memory_format_version.json",
)


class BundleSecurityError(ValueError):
    """Raised when an imported migration bundle violates path-traversal, symlink, or size bounds."""


def _is_allowed_bundle_rel(rel_posix: str) -> bool:
    clean = rel_posix.strip().lstrip("/")
    if not clean or clean.startswith("/") or "\\" in clean:
        return False
    parts = Path(clean).parts
    if not parts or ".." in parts or "." in parts:
        return False
    if clean in _EXPORT_INCLUDE_FILES or clean in _EXPORT_SAFE_STATE_FILES:
        return True
    if parts[0] in _EXPORT_INCLUDE_DIRS and len(parts) >= 2:
        return True
    return False


def export_workspace_bundle(
    workspace: Workspace,
    dest_path: Path,
    *,
    include_state: bool = True,
) -> dict[str, Any]:
    """Export workspace memories, archives, graphs, and optional safe OAuth state into a portable `.bm-bundle` ZIP."""
    workspace.init()
    dest = dest_path.expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)

    exported_files: list[str] = []
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in _EXPORT_INCLUDE_FILES:
            fp = workspace.root / rel
            if fp.is_file() and not fp.is_symlink():
                zf.write(fp, arcname=rel)
                exported_files.append(rel)

        for dname in _EXPORT_INCLUDE_DIRS:
            dpath = workspace.root / dname
            if not dpath.is_dir():
                continue
            for fp in sorted(dpath.rglob("*")):
                if not fp.is_file() or fp.is_symlink():
                    continue
                rel = fp.relative_to(workspace.root).as_posix()
                zf.write(fp, arcname=rel)
                exported_files.append(rel)

        if include_state:
            for rel in _EXPORT_SAFE_STATE_FILES:
                fp = workspace.root / rel
                if fp.is_file() and not fp.is_symlink():
                    zf.write(fp, arcname=rel)
                    exported_files.append(rel)

        manifest = {
            "format_version": BUNDLE_FORMAT_VERSION,
            "exported_at": utc_now_iso(),
            "file_count": len(exported_files),
        }
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))

    return {
        "bundle_path": str(dest),
        "file_count": len(exported_files),
        "size_bytes": dest.stat().st_size,
    }


def import_workspace_bundle(
    workspace: Workspace,
    source: Path | bytes,
) -> dict[str, Any]:
    """Safely validate and import a `.bm-bundle` ZIP into workspace (strict Zip-Slip & symlink defense)."""
    workspace.init()
    ws_root = workspace.root.resolve()

    bio: Path | io.BytesIO = io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else Path(source).expanduser().resolve()
    try:
        zf = zipfile.ZipFile(bio, "r")
    except zipfile.BadZipFile as exc:
        raise BundleSecurityError("Invalid ZIP migration bundle") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > _MAX_BUNDLE_FILES:
            raise BundleSecurityError(f"Bundle contains too many entries (>{_MAX_BUNDLE_FILES})")

        total_size = 0
        validated: list[tuple[zipfile.ZipInfo, Path, str]] = []
        for info in infos:
            if info.is_dir():
                continue
            fname = info.filename
            if fname == "manifest.json":
                continue

            # Reject symlinks embedded in Unix ZIP external_attr
            unix_mode = info.external_attr >> 16
            if unix_mode and stat.S_ISLNK(unix_mode):
                raise BundleSecurityError(f"Symlink entry forbidden in bundle: {fname!r}")

            if not _is_allowed_bundle_rel(fname):
                raise BundleSecurityError(f"Disallowed or unsafe path in bundle: {fname!r}")

            target = (ws_root / fname).resolve()
            try:
                target.relative_to(ws_root)
            except ValueError as exc:
                raise BundleSecurityError(f"Path traversal detected: {fname!r}") from exc

            total_size += max(0, int(info.file_size))
            if total_size > _MAX_BUNDLE_EXPANDED_BYTES:
                raise BundleSecurityError("Expanded bundle size exceeds safety limit")
            validated.append((info, target, fname))

        if not validated:
            raise BundleSecurityError("Bundle contains no importable workspace files")

        workspace.snapshot("pre-bundle-import")

        imported: list[str] = []
        for info, target, rel in validated:
            target.parent.mkdir(parents=True, exist_ok=True)
            data = zf.read(info.filename)
            tmp = target.with_name(f".{target.name}.import_tmp")
            tmp.write_bytes(data)
            tmp.replace(target)
            imported.append(rel)

    snap = workspace.snapshot(f"import bundle: {len(imported)} file(s)")
    return {
        "ok": True,
        "imported_count": len(imported),
        "commit": snap.get("commit", ""),
    }
