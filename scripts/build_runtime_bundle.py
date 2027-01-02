#!/usr/bin/env python3
"""Build a lightweight, deterministic `BetterMe-Edge-runtime.zip` + `.sha256` for zero-reinstall hot updates."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import zipfile


def build_runtime_bundle(project_root: Path, output_dir: Path, *, min_shell_version: int = 2) -> tuple[Path, Path, str]:
    root = project_root.expanduser().resolve()
    src_dir = root / "src"
    sys.path.insert(0, str(src_dir))
    from better_me_edge import __version__ as edge_version
    from better_me_protocol.schema import PROTOCOL_VERSION

    output_dir.mkdir(parents=True, exist_ok=True)
    zip_path = output_dir / "BetterMe-Edge-runtime.zip"
    sha_path = output_dir / "BetterMe-Edge-runtime.sha256"

    manifest = {
        "version": edge_version,
        "protocol_version": PROTOCOL_VERSION,
        "min_shell_version": int(min_shell_version),
    }

    entries: list[tuple[str, bytes]] = [
        ("runtime_manifest.json", (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    ]

    for pkg in ("better_me_edge", "better_me_protocol"):
        pkg_dir = src_dir / pkg
        if not pkg_dir.is_dir():
            raise FileNotFoundError(f"Missing package directory: {pkg_dir}")
        for fpath in sorted(pkg_dir.rglob("*")):
            if not fpath.is_file():
                continue
            rel = fpath.relative_to(src_dir)
            if "__pycache__" in rel.parts or fpath.suffix in (".pyc", ".pyo") or fpath.name == ".DS_Store":
                continue
            entries.append((rel.as_posix(), fpath.read_bytes()))

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in sorted(entries, key=lambda x: x[0]):
            zinfo = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zinfo, data)

    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    sha_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
    return zip_path, sha_path, digest


def main() -> int:
    parser = argparse.ArgumentParser(description="Build BetterMe-Edge-runtime.zip and SHA-256 checksum.")
    parser.add_argument("--project-root", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("--output-dir", default=str(Path(__file__).resolve().parent.parent / "dist"))
    args = parser.parse_args()
    zip_path, sha_path, digest = build_runtime_bundle(Path(args.project_root), Path(args.output_dir))
    print(f"Built {zip_path} ({zip_path.stat().st_size} bytes)")
    print(f"SHA256 {digest} -> {sha_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
