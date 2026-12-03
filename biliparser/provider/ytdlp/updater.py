"""Persistent yt-dlp overlay manager, PyPI update checker, and in-process hot reloader."""

import asyncio
import hashlib
import importlib
import importlib.metadata
import os
import re
import shlex
import shutil
import subprocess
import sys
import zipfile
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

import httpx

from ...storage.cache import RedisCache
from ...utils import logger
from .oauth import _proxy_from_env

_UPDATER_LOCK = asyncio.Lock()
_VERSION_RE = re.compile(r"""^__version__\s*=\s*['"]([^'"]+)['"]""", re.MULTILINE)


def get_ytdlp_persist_dir() -> Path:
    """Return directory for persistent yt-dlp wheel overlay."""
    configured = os.environ.get("YTDLP_PERSIST_DIR", "").strip()
    if configured:
        return Path(configured)
    data_dir = Path("/app/data")
    if data_dir.is_dir():
        return data_dir / "ytdlp_pkg"
    return Path.cwd() / "data" / "ytdlp_pkg"


def _read_version_from_dir(base_dir: Path) -> str | None:
    """Read yt_dlp.__version__ from base_dir/yt_dlp/version.py without importing."""
    version_file = base_dir / "yt_dlp" / "version.py"
    if not version_file.is_file():
        return None
    try:
        content = version_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = _VERSION_RE.search(content)
    return match.group(1).strip() if match else None


def parse_version_key(ver: str | None) -> tuple[tuple[int, int, str], ...]:
    """Parse version string into comparable segment tuples."""
    if not ver:
        return ()
    parts: list[tuple[int, int, str]] = []
    for token in re.findall(r"\d+|[a-zA-Z]+", ver.strip()):
        if token.isdigit():
            parts.append((1, int(token), ""))
        else:
            parts.append((0, 0, token.lower()))
    return tuple(parts)


def _is_same_path(entry: str, target: Path) -> bool:
    try:
        return Path(entry or ".").resolve() == target.resolve()
    except (OSError, RuntimeError, ValueError):
        return entry == str(target)


def get_persisted_ytdlp_version() -> str | None:
    """Return version installed in the persistent overlay directory, or None."""
    return _read_version_from_dir(get_ytdlp_persist_dir())


def get_bundled_ytdlp_version() -> str | None:
    """Return version of yt-dlp bundled in sys.path excluding persist_dir."""
    persist_dir = get_ytdlp_persist_dir()
    for entry in list(sys.path):
        try:
            entry_path = Path(entry or ".").resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if _is_same_path(str(entry_path), persist_dir):
            continue
        ver = _read_version_from_dir(entry_path)
        if ver:
            return ver
    return None


def activate_persisted_ytdlp() -> bool:
    """Ensure persisted yt-dlp takes precedence on sys.path iff newer than bundled."""
    persist_dir = get_ytdlp_persist_dir()
    overlay_ver = get_persisted_ytdlp_version()
    bundled_ver = get_bundled_ytdlp_version()

    if overlay_ver and (bundled_ver is None or parse_version_key(overlay_ver) > parse_version_key(bundled_ver)):
        persist_str = str(persist_dir)
        sys.path[:] = [p for p in sys.path if not _is_same_path(p, persist_dir)]
        sys.path.insert(0, persist_str)

        bin_dir = persist_dir / "bin"
        if bin_dir.is_dir():
            bin_str = str(bin_dir)
            current_path = os.environ.get("PATH", "")
            path_parts = [p for p in current_path.split(os.pathsep) if p and not _is_same_path(p, bin_dir)]
            os.environ["PATH"] = os.pathsep.join([bin_str, *path_parts])
        return True

    sys.path[:] = [p for p in sys.path if not _is_same_path(p, persist_dir)]
    return False


def reload_ytdlp_in_process() -> str:
    """Activate overlay if valid, purge cached yt_dlp/yt_dlp_ejs modules, and rebind provider refs."""
    activate_persisted_ytdlp()

    for name in list(sys.modules):
        if name == "yt_dlp" or name.startswith("yt_dlp.") or name == "yt_dlp_ejs" or name.startswith("yt_dlp_ejs."):
            del sys.modules[name]

    importlib.invalidate_caches()

    import yt_dlp
    import yt_dlp.utils
    import yt_dlp.version

    prov_mod = sys.modules.get("biliparser.provider.ytdlp.provider")
    if prov_mod is not None:
        prov_mod.yt_dlp = yt_dlp
        prov_mod.DownloadCancelled = yt_dlp.utils.DownloadCancelled
        prov_mod.DownloadError = yt_dlp.utils.DownloadError
        prov_mod.ExtractorError = yt_dlp.utils.ExtractorError

    oauth_mod = sys.modules.get("biliparser.provider.ytdlp.oauth")
    if oauth_mod is not None:
        oauth_mod._PATCHED_YTDLP = False
        oauth_mod.patch_ytdlp_tv_oauth()

    netease_mod = sys.modules.get("biliparser.provider.ytdlp.netease")
    if netease_mod is not None:
        netease_mod._PATCHED_NETEASE = False
        netease_mod.patch_ytdlp_netease_geo()

    twitter_mod = sys.modules.get("biliparser.provider.ytdlp.twitter")
    if twitter_mod is not None:
        twitter_mod._PATCHED_TWITTER = False
        twitter_mod.patch_ytdlp_twitter_fallback()

    urls_mod = sys.modules.get("biliparser.provider.ytdlp.urls")
    if urls_mod is not None:
        urls_mod._dedicated_extractor_classes.cache_clear()

    return str(getattr(yt_dlp.version, "__version__", "unknown"))


def _get_deno_version() -> str | None:
    deno_bin = shutil.which("deno")
    if not deno_bin:
        return None
    try:
        res = subprocess.run(  # noqa: S603
            [deno_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            return res.stdout.splitlines()[0].strip()
    except Exception:
        return None
    return None


def get_active_ytdlp_info() -> dict[str, str | bool | None]:
    """Return active yt-dlp/ejs/deno versions and persistence overlay status."""
    import yt_dlp.version

    active_version = str(getattr(yt_dlp.version, "__version__", "unknown"))
    try:
        ejs_version = importlib.metadata.version("yt-dlp-ejs")
    except importlib.metadata.PackageNotFoundError:
        ejs_version = "unknown"

    bundled_version = get_bundled_ytdlp_version()
    persisted_version = get_persisted_ytdlp_version()
    persist_dir = get_ytdlp_persist_dir()
    is_persisted_active = bool(
        persisted_version
        and active_version == persisted_version
        and any(_is_same_path(p, persist_dir) for p in sys.path)
    )

    return {
        "active_version": active_version,
        "ejs_version": ejs_version,
        "bundled_version": bundled_version,
        "persisted_version": persisted_version,
        "is_persisted_active": is_persisted_active,
        "persist_dir": str(persist_dir),
        "deno_version": _get_deno_version(),
    }


async def _fetch_pypi_package(client: httpx.AsyncClient, package: str) -> dict[str, Any]:
    resp = await client.get(f"https://pypi.org/pypi/{package}/json")
    resp.raise_for_status()
    return resp.json()


def _pick_wheel(release_files: list[dict[str, Any]]) -> tuple[str, str, str]:
    wheels = [f for f in release_files if f.get("packagetype") == "bdist_wheel" and f.get("url")]
    if not wheels:
        raise RuntimeError("PyPI 未提供可用的 bdist_wheel 安装包")
    chosen = next((f for f in wheels if str(f.get("filename", "")).endswith("py3-none-any.whl")), wheels[0])
    filename = str(chosen.get("filename") or "")
    url = str(chosen["url"])
    sha256 = str((chosen.get("digests") or {}).get("sha256") or "")
    if not sha256:
        raise RuntimeError(f"PyPI wheel 缺少 sha256 校验值: {filename}")
    return filename, url, sha256


def _safe_extract_wheel(wheel_bytes: bytes, dest_dir: Path) -> None:
    """Verify ZipSlip safety and extract all wheel files into dest_dir."""
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(BytesIO(wheel_bytes)) as zf:
        for member in zf.infolist():
            name = member.filename
            member_path = PurePosixPath(name)
            if member_path.is_absolute() or name.startswith(("/", "\\")) or ".." in member_path.parts:
                raise ValueError(f"检测到不安全的 wheel 路径: {name}")
            target = (dest_dir / member_path).resolve()
            if not target.is_relative_to(dest_resolved):
                raise ValueError(f"检测到越界 wheel 路径: {name}")
        zf.extractall(dest_dir)


async def _clear_ytdlp_info_cache() -> None:
    try:
        cache = RedisCache()
        if hasattr(cache, "scan_iter"):
            keys = [key async for key in cache.scan_iter("ytdlp:info:*")]
            if keys:
                await cache.delete(*keys)
        elif hasattr(cache, "cache") and isinstance(cache.cache, dict):
            keys = [k for k in list(cache.cache) if isinstance(k, str) and k.startswith("ytdlp:info:")]
            for k in keys:
                await cache.delete(k)
    except Exception as err:
        logger.warning(f"清理 ytdlp Redis 缓存失败: {err}")


async def _check_updates_with_client(client: httpx.AsyncClient) -> dict[str, Any]:
    info = get_active_ytdlp_info()
    active_ytdlp = str(info["active_version"] or "0")
    active_ejs = str(info["ejs_version"] or "0")

    ytdlp_pkg, ejs_pkg = await asyncio.gather(
        _fetch_pypi_package(client, "yt-dlp"),
        _fetch_pypi_package(client, "yt-dlp-ejs"),
    )
    latest_ytdlp = str((ytdlp_pkg.get("info") or {}).get("version") or "")
    latest_ejs = str((ejs_pkg.get("info") or {}).get("version") or "")

    ytdlp_files = ytdlp_pkg.get("urls") or (ytdlp_pkg.get("releases") or {}).get(latest_ytdlp) or []
    ejs_files = ejs_pkg.get("urls") or (ejs_pkg.get("releases") or {}).get(latest_ejs) or []

    ytdlp_wheel = _pick_wheel(ytdlp_files)
    ejs_wheel = _pick_wheel(ejs_files)

    has_ytdlp_update = bool(latest_ytdlp and parse_version_key(latest_ytdlp) > parse_version_key(active_ytdlp))
    has_ejs_update = bool(
        latest_ejs and (active_ejs == "unknown" or parse_version_key(latest_ejs) > parse_version_key(active_ejs))
    )

    return {
        "active_version": active_ytdlp,
        "latest_version": latest_ytdlp,
        "has_ytdlp_update": has_ytdlp_update,
        "ytdlp_wheel": {
            "filename": ytdlp_wheel[0],
            "url": ytdlp_wheel[1],
            "sha256": ytdlp_wheel[2],
        },
        "ejs_version": active_ejs,
        "latest_ejs_version": latest_ejs,
        "has_ejs_update": has_ejs_update,
        "ejs_wheel": {
            "filename": ejs_wheel[0],
            "url": ejs_wheel[1],
            "sha256": ejs_wheel[2],
        },
        "has_update": has_ytdlp_update or has_ejs_update,
    }


async def check_ytdlp_updates() -> dict[str, Any]:
    """Query PyPI for latest yt-dlp and yt-dlp-ejs versions and wheel metadata."""
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, proxy=_proxy_from_env()) as client:
        return await _check_updates_with_client(client)


async def _download_and_verify_wheel(client: httpx.AsyncClient, wheel: dict[str, str]) -> bytes:
    resp = await client.get(wheel["url"])
    resp.raise_for_status()
    content = resp.content
    actual_sha = hashlib.sha256(content).hexdigest().lower()
    expected_sha = wheel["sha256"].lower()
    if actual_sha != expected_sha:
        raise ValueError(f"Wheel {wheel['filename']} SHA256 校验失败: expected {expected_sha}, got {actual_sha}")
    return content


async def update_ytdlp_persistent() -> dict[str, Any]:
    """Download latest yt-dlp & yt-dlp-ejs wheels from PyPI into persistent overlay and hot-reload."""
    async with _UPDATER_LOCK:
        info = get_active_ytdlp_info()
        previous_version = str(info["active_version"] or "unknown")
        persist_dir = get_ytdlp_persist_dir()

        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True, proxy=_proxy_from_env()) as client:
            check_res = await _check_updates_with_client(client)
            if not check_res["has_update"]:
                return {
                    "updated": False,
                    "previous_version": previous_version,
                    "new_version": previous_version,
                    "ejs_version": info["ejs_version"],
                    "persist_dir": str(persist_dir),
                    "message": f"当前已是最新版本 ({previous_version})，无需更新。",
                }

            ytdlp_bytes, ejs_bytes = await asyncio.gather(
                _download_and_verify_wheel(client, check_res["ytdlp_wheel"]),
                _download_and_verify_wheel(client, check_res["ejs_wheel"]),
            )

        persist_dir.parent.mkdir(parents=True, exist_ok=True)
        staging_dir = persist_dir.parent / f".ytdlp_pkg_staging_{uuid4().hex}"
        backup_dir = persist_dir.parent / f".ytdlp_pkg_backup_{uuid4().hex}"
        try:
            staging_dir.mkdir(parents=True, exist_ok=True)
            _safe_extract_wheel(ytdlp_bytes, staging_dir)
            _safe_extract_wheel(ejs_bytes, staging_dir)

            bin_dir = staging_dir / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            wrapper = bin_dir / "yt-dlp"
            wrapper.write_text(
                f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m yt_dlp "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)

            if persist_dir.exists():
                persist_dir.rename(backup_dir)
            try:
                staging_dir.rename(persist_dir)
            except Exception:
                if backup_dir.exists() and not persist_dir.exists():
                    backup_dir.rename(persist_dir)
                raise
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)
            shutil.rmtree(backup_dir, ignore_errors=True)

        new_version = reload_ytdlp_in_process()
        await _clear_ytdlp_info_cache()
        new_info = get_active_ytdlp_info()
        logger.info(
            f"yt-dlp 持久化热更新完成: {previous_version} -> {new_version} (ejs {new_info['ejs_version']}, dir={persist_dir})"
        )
        return {
            "updated": True,
            "previous_version": previous_version,
            "new_version": new_version,
            "ejs_version": new_info["ejs_version"],
            "persist_dir": str(persist_dir),
            "message": f"yt-dlp 已更新并持久化：{previous_version} → {new_version}（ejs {new_info['ejs_version']}）",
        }


async def reset_ytdlp_persistent() -> dict[str, Any]:
    """Remove persisted yt-dlp overlay and reload bundled yt-dlp in-process."""
    async with _UPDATER_LOCK:
        info = get_active_ytdlp_info()
        previous_version = str(info["active_version"] or "unknown")
        persist_dir = get_ytdlp_persist_dir()
        existed = persist_dir.exists()
        if existed:
            shutil.rmtree(persist_dir)
        new_version = reload_ytdlp_in_process()
        await _clear_ytdlp_info_cache()
        new_info = get_active_ytdlp_info()
        logger.info(f"yt-dlp 持久化覆盖层重置: existed={existed}, {previous_version} -> {new_version}")
        return {
            "reset": existed,
            "previous_version": previous_version,
            "new_version": new_version,
            "ejs_version": new_info["ejs_version"],
            "persist_dir": str(persist_dir),
            "message": (
                f"已清除持久化覆盖层并恢复内置版本：{new_version}"
                if existed
                else f"当前未使用持久化覆盖层，仍为内置版本：{new_version}"
            ),
        }
