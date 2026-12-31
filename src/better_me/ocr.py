"""Cross-platform local offline OCR for screenshots (macOS Apple Vision + Linux RapidOCR ONNX)."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import subprocess
import tempfile
import threading
from typing import Any
import uuid


_SWIFT_OCR_SOURCE = r"""
import Foundation
import Vision
import AppKit

guard CommandLine.arguments.count > 1 else {
    fputs("Usage: vision_ocr <image_path>\n", stderr)
    exit(2)
}

let path = CommandLine.arguments[1]
guard let image = NSImage(contentsOfFile: path),
      let tiff = image.tiffRepresentation,
      let bitmap = NSBitmapImageRep(data: tiff),
      let cgImage = bitmap.cgImage else {
    exit(1)
}

let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true
request.recognitionLanguages = ["zh-Hans", "en-US"]

let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
do {
    try handler.perform([request])
    let observations = request.results ?? []
    for obs in observations {
        if let top = obs.topCandidates(1).first {
            print(top.string)
        }
    }
} catch {
    fputs("OCR error: \(error)\n", stderr)
    exit(1)
}
"""

_VISION_BUILD_LOCK = threading.Lock()
_RAPID_OCR_LOCK = threading.Lock()
_RAPID_OCR_ENGINE: Any = None
_RAPID_OCR_UNAVAILABLE = False


def _ensure_vision_binary(cache_dir: Path) -> Path | None:
    if platform.system() != "Darwin":
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    bin_path = cache_dir / "vision_ocr"
    if bin_path.is_file():
        return bin_path
    with _VISION_BUILD_LOCK:
        if bin_path.is_file():
            return bin_path
        src_path = cache_dir / f"vision_ocr.{os.getpid()}.{uuid.uuid4().hex[:6]}.swift"
        tmp_bin = cache_dir / f"vision_ocr.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
        mod_cache = cache_dir / "module_cache"
        mod_cache.mkdir(parents=True, exist_ok=True)
        try:
            src_path.write_text(_SWIFT_OCR_SOURCE, encoding="utf-8")
            res = subprocess.run(
                ["swiftc", "-O", "-module-cache-path", str(mod_cache), str(src_path), "-o", str(tmp_bin)],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            if res.returncode != 0 or not tmp_bin.is_file():
                return None
            os.replace(tmp_bin, bin_path)
            return bin_path
        except (OSError, subprocess.TimeoutExpired):
            return None
        finally:
            src_path.unlink(missing_ok=True)
            tmp_bin.unlink(missing_ok=True)


def _ocr_with_apple_vision(image_bytes: bytes, *, cache_dir: Path, suffix: str = ".png") -> str:
    bin_path = _ensure_vision_binary(cache_dir)
    if bin_path is None:
        return ""
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
            tmp.write(image_bytes)
            tmp.flush()
            res = subprocess.run(
                [str(bin_path), tmp.name],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            if res.returncode != 0:
                return ""
            lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            return " | ".join(lines)[:1500]
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _get_rapid_ocr_engine() -> Any:
    global _RAPID_OCR_ENGINE, _RAPID_OCR_UNAVAILABLE
    if _RAPID_OCR_UNAVAILABLE:
        return None
    if _RAPID_OCR_ENGINE is not None:
        return _RAPID_OCR_ENGINE
    with _RAPID_OCR_LOCK:
        if _RAPID_OCR_UNAVAILABLE:
            return None
        if _RAPID_OCR_ENGINE is not None:
            return _RAPID_OCR_ENGINE
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]

            _RAPID_OCR_ENGINE = RapidOCR()
            return _RAPID_OCR_ENGINE
        except Exception:  # noqa: BLE001
            _RAPID_OCR_UNAVAILABLE = True
            return None


def _ocr_with_rapidocr(image_bytes: bytes, *, suffix: str = ".png") -> str:
    engine = _get_rapid_ocr_engine()
    if engine is None:
        return ""
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
            tmp.write(image_bytes)
            tmp.flush()
            result, _elapse = engine(tmp.name)
    except Exception:  # noqa: BLE001
        return ""
    if not result:
        return ""
    lines: list[str] = []
    for item in result:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            txt = str(item[1] or "").strip()
            if txt:
                lines.append(txt)
    return " | ".join(lines)[:1500]


def detect_ocr_backend(*, cache_dir: Path | None = None) -> str:
    """Return active local OCR backend: 'apple_vision' | 'rapidocr' | 'none'."""
    if platform.system() == "Darwin":
        if cache_dir is not None:
            if _ensure_vision_binary(cache_dir) is not None:
                return "apple_vision"
        else:
            import shutil

            if shutil.which("swiftc"):
                return "apple_vision"
    if _get_rapid_ocr_engine() is not None:
        return "rapidocr"
    return "none"


def ocr_image_bytes(image_bytes: bytes, *, cache_dir: Path, suffix: str = ".png") -> str:
    """Run local offline OCR on raw image bytes (Apple Vision on macOS, RapidOCR ONNX on Linux/Docker)."""
    if not image_bytes:
        return ""
    if platform.system() == "Darwin":
        out = _ocr_with_apple_vision(image_bytes, cache_dir=cache_dir, suffix=suffix)
        if out:
            return out
    return _ocr_with_rapidocr(image_bytes, suffix=suffix)
