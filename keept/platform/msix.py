"""MSIX package identity (Microsoft Store build).

The same PyInstaller build runs either from the Inno Setup installer or inside an MSIX
package. Inside a package Windows gives the process an identity, and a few things change:
autostart uses the manifest's StartupTask instead of the Run key, the Store delivers updates
(no GitHub check) and data lives in the package's own folder, which Windows deletes when the
app is uninstalled.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

STARTUP_TASK_ID = "KeepTStartup"  # must match desktop:StartupTask TaskId in tools/build_msix.py
APPMODEL_ERROR_NO_PACKAGE = 15700
ERROR_INSUFFICIENT_BUFFER = 122


@lru_cache(maxsize=1)
def package_family_name() -> str | None:
    """The package family name when running from an MSIX package, else None."""
    if sys.platform != "win32" or os.environ.get("KEEPT_FORCE_UNPACKAGED"):
        return None
    try:
        fn = ctypes.WinDLL("kernel32").GetCurrentPackageFamilyName
    except (OSError, AttributeError):  # pragma: no cover - Windows 7
        return None
    length = ctypes.c_uint32(0)
    rc = fn(ctypes.byref(length), None)
    if rc == APPMODEL_ERROR_NO_PACKAGE or rc != ERROR_INSUFFICIENT_BUFFER:
        return None
    buf = ctypes.create_unicode_buffer(length.value)
    if fn(ctypes.byref(length), buf) != 0:
        return None
    return buf.value or None


def is_packaged() -> bool:
    return package_family_name() is not None


def package_cache_dir() -> Path | None:
    """%LOCALAPPDATA%\\Packages\\<family>\\LocalCache: removed together with the package.

    Windows would redirect writes to %APPDATA% and %LOCALAPPDATA% to this folder anyway;
    using it directly means Explorer (outside the package) sees the same files."""
    family = package_family_name()
    if not family:
        return None
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return base / "Packages" / family / "LocalCache"


def _startup_task():
    import asyncio

    from winrt.windows.applicationmodel import StartupTask

    async def get():
        return await StartupTask.get_async(STARTUP_TASK_ID)

    return asyncio.run(get())


def startup_task_enabled() -> bool:
    from winrt.windows.applicationmodel import StartupTaskState

    try:
        state = _startup_task().state
    except Exception as exc:  # noqa: BLE001
        log.error("Could not read the startup task: %s", exc)
        return False
    return state in (StartupTaskState.ENABLED, StartupTaskState.ENABLED_BY_POLICY)


def set_startup_task(enabled: bool) -> bool:
    """Enable or disable the StartupTask. Returns the resulting state (True = enabled).

    When the user turned KeepT off in Settings > Apps > Startup, Windows does not let the app
    turn it back on by itself (state DISABLED_BY_USER); the user has to do it there."""
    import asyncio

    from winrt.windows.applicationmodel import StartupTaskState

    try:
        task = _startup_task()
        if not enabled:
            task.disable()
            return False

        async def enable():
            return await task.request_enable_async()

        state = asyncio.run(enable())
        log.info("Startup task state: %s", state)
        return state in (StartupTaskState.ENABLED, StartupTaskState.ENABLED_BY_POLICY)
    except Exception as exc:  # noqa: BLE001
        log.error("Could not change the startup task: %s", exc)
        return startup_task_enabled()
