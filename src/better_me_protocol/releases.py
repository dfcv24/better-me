"""Shared GitHub Releases version check & safe asset URL helpers for Better Me Brain and Edge."""

from __future__ import annotations

import json
import os
import re
from typing import Any
import urllib.error
import urllib.request
from urllib.parse import urlparse

DEFAULT_RELEASE_REPO = "dfcv24/better-me"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ALLOWED_RELEASE_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_TAG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DEFAULT_ASSET_NAMES = {
    "android": "BetterMe-Edge-android.apk",
    "macos": "BetterMe-Edge-macos.dmg",
    "windows": "BetterMe-Edge-windows-x64.zip",
    "runtime": "BetterMe-Edge-runtime.zip",
    "runtime_sha256": "BetterMe-Edge-runtime.sha256",
}


def get_release_repo() -> str:
    raw = (os.environ.get("BETTER_ME_RELEASE_REPO") or "").strip()
    if raw and _REPO_RE.match(raw):
        return raw
    return DEFAULT_RELEASE_REPO


def _split_version(raw: str) -> tuple[tuple[int, ...], str]:
    clean = (raw or "").strip()
    if clean.startswith(("v", "V")):
        clean = clean[1:].strip()
    clean = clean.split("+", 1)[0]
    if "-" in clean:
        core, prerelease = clean.split("-", 1)
    else:
        core, prerelease = clean, ""
    nums: list[int] = []
    for part in core.split("."):
        m = re.match(r"^(\d+)", part.strip())
        if not m:
            break
        nums.append(int(m.group(1)))
    if not nums:
        return (0,), prerelease
    return tuple(nums), prerelease


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if semantic version `latest` is strictly newer than `current`."""
    l_nums, l_pre = _split_version(latest)
    c_nums, c_pre = _split_version(current)
    max_len = max(len(l_nums), len(c_nums))
    l_pad = l_nums + (0,) * (max_len - len(l_nums))
    c_pad = c_nums + (0,) * (max_len - len(c_nums))
    if l_pad != c_pad:
        return l_pad > c_pad
    # Same numeric core: stable release is newer than prerelease
    if bool(l_pre) != bool(c_pre):
        return (not l_pre) and bool(c_pre)
    return l_pre > c_pre


def is_safe_release_url(url: str) -> bool:
    """Allow only HTTPS URLs hosted on official GitHub release domains."""
    clean = (url or "").strip()
    if not clean or "\\" in clean:
        return False
    try:
        parsed = urlparse(clean)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    host = (parsed.hostname or "").lower()
    return host in _ALLOWED_RELEASE_HOSTS


def normalize_github_release(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a GitHub `/releases/latest` JSON payload into a compact, safe structure."""
    tag_name = str(raw.get("tag_name") or "").strip()
    version = tag_name[1:].strip() if tag_name.startswith(("v", "V")) else tag_name
    html_url = str(raw.get("html_url") or "").strip()
    if not is_safe_release_url(html_url):
        html_url = ""
    published_at = str(raw.get("published_at") or "").strip()
    notes = str(raw.get("body") or "").strip()[:2000]

    assets: dict[str, dict[str, Any]] = {}
    for item in raw.get("assets") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        dl_url = str(item.get("browser_download_url") or "").strip()
        if not name or not is_safe_release_url(dl_url):
            continue
        lower = name.lower()
        size = int(item.get("size") or 0) if str(item.get("size") or "").isdigit() else 0
        entry = {"name": name, "url": dl_url, "size": size}
        if lower.endswith(".apk") and "android" not in assets:
            assets["android"] = entry
        elif lower.endswith(".dmg") and "macos" not in assets:
            assets["macos"] = entry
        elif ("windows" in lower and lower.endswith((".zip", ".exe", ".msi"))) and "windows" not in assets:
            assets["windows"] = entry
        elif lower == "betterme-edge-runtime.zip" and "runtime" not in assets:
            assets["runtime"] = entry
        elif lower == "betterme-edge-runtime.sha256" and "runtime_sha256" not in assets:
            assets["runtime_sha256"] = entry

    return {
        "tag_name": tag_name,
        "version": version,
        "html_url": html_url,
        "published_at": published_at,
        "notes": notes,
        "assets": assets,
    }


def _parse_tag_from_release_location(repo: str, location: str) -> dict[str, Any]:
    """Build normalized release metadata from a `github.com/<repo>/releases/tag/<tag>` redirect URL."""
    loc = (location or "").strip()
    if loc.startswith("/"):
        loc = f"https://github.com{loc}"
    if not is_safe_release_url(loc):
        raise ValueError(f"Unexpected redirect URL: {location!r}")
    parsed = urlparse(loc)
    prefix = f"/{repo}/releases/tag/"
    if not parsed.path.lower().startswith(prefix.lower()):
        raise ValueError(f"Redirect does not point to a release tag: {loc!r}")
    tag_name = parsed.path[len(prefix) :].strip().strip("/")
    if not tag_name or not _TAG_RE.match(tag_name):
        raise ValueError(f"Invalid release tag in redirect: {tag_name!r}")
    version = tag_name[1:].strip() if tag_name.startswith(("v", "V")) else tag_name
    html_url = f"https://github.com/{repo}/releases/tag/{tag_name}"
    assets = {
        plat: {
            "name": fname,
            "url": f"https://github.com/{repo}/releases/download/{tag_name}/{fname}",
            "size": 0,
        }
        for plat, fname in _DEFAULT_ASSET_NAMES.items()
    }
    return {
        "tag_name": tag_name,
        "version": version,
        "html_url": html_url,
        "published_at": "",
        "notes": "",
        "assets": assets,
    }


def fetch_latest_github_release_via_redirect(
    repo: str | None = None,
    *,
    timeout_sec: float = 8.0,
) -> dict[str, Any]:
    """Resolve latest release tag via `github.com/<repo>/releases/latest` 302 redirect (no API rate limit)."""
    target_repo = (repo or get_release_repo()).strip()
    if not _REPO_RE.match(target_repo):
        raise ValueError(f"Invalid release repo: {target_repo!r}")
    url = f"https://github.com/{target_repo}/releases/latest"

    class _CaptureRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    opener = urllib.request.build_opener(_CaptureRedirect())
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "better-me-updater/1"},
        method="HEAD",
    )
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            final_url = resp.geturl()
            return _parse_tag_from_release_location(target_repo, final_url)
    except urllib.error.HTTPError as exc:
        if exc.code in (301, 302, 303, 307, 308):
            loc = (exc.headers.get("Location") if exc.headers else "") or ""
            return _parse_tag_from_release_location(target_repo, loc)
        raise


def fetch_latest_github_release(
    repo: str | None = None,
    *,
    timeout_sec: float = 8.0,
) -> dict[str, Any]:
    """Fetch latest GitHub Release: try REST API first (gets notes/sizes), fall back to 302 redirect on rate limit."""
    target_repo = (repo or get_release_repo()).strip()
    if not _REPO_RE.match(target_repo):
        raise ValueError(f"Invalid release repo: {target_repo!r}")
    url = f"https://api.github.com/repos/{target_repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "better-me-updater/1",
    }
    gh_token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict) or not data.get("tag_name"):
            raise ValueError("GitHub release response missing tag_name")
        return normalize_github_release(data)
    except urllib.error.HTTPError as api_exc:
        if api_exc.code in (403, 429):
            return fetch_latest_github_release_via_redirect(target_repo, timeout_sec=timeout_sec)
        raise
