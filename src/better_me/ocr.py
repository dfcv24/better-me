"""Zero-dependency local macOS Apple Vision OCR for reading screenshots offline."""

from __future__ import annotations

from pathlib import Path
import platform
import subprocess
import tempfile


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


def _ensure_vision_binary(cache_dir: Path) -> Path | None:
    if platform.system() != "Darwin":
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    bin_path = cache_dir / "vision_ocr"
    if bin_path.is_file():
        return bin_path
    src_path = cache_dir / "vision_ocr.swift"
    mod_cache = cache_dir / "module_cache"
    mod_cache.mkdir(parents=True, exist_ok=True)
    src_path.write_text(_SWIFT_OCR_SOURCE, encoding="utf-8")
    res = subprocess.run(
        ["swiftc", "-O", "-module-cache-path", str(mod_cache), str(src_path), "-o", str(bin_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if res.returncode != 0 or not bin_path.is_file():
        return None
    return bin_path


def ocr_image_bytes(image_bytes: bytes, *, cache_dir: Path, suffix: str = ".png") -> str:
    """Run local Apple Vision OCR on raw image bytes. Returns extracted text or empty string."""
    if not image_bytes:
        return ""
    bin_path = _ensure_vision_binary(cache_dir)
    if bin_path is None:
        return ""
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
