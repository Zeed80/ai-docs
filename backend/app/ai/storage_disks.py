"""Storage disk discovery and validation for downloaded AI models.

Supports two storage targets:
  - ``primary``: the default root/Docker volume storage (WD Black NVMe, ``/``).
  - ``extra``: an optional secondary NVMe mounted at ``/mnt/scratch-nvme``
    (overridable via ``EXTRA_MODELS_MOUNT`` for tests/custom hosts).

Safety invariant: when ``/mnt/scratch-nvme`` is NOT mounted (an empty directory
on ``/``), its filesystem ``st_dev`` equals the primary storage's ``st_dev``.
``is_extra_disk_mounted`` checks ``st_dev`` inequality so downloads requested
for ``extra`` fail closed instead of silently filling the primary root disk.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Literal

StorageDiskId = Literal["primary", "extra"]

DEFAULT_EXTRA_MOUNT = "/mnt/scratch-nvme"


def extra_mount_root() -> Path:
    """Return the configured mount point for the extra model storage disk."""
    raw = (os.environ.get("EXTRA_MODELS_MOUNT") or DEFAULT_EXTRA_MOUNT).strip()
    return Path(raw or DEFAULT_EXTRA_MOUNT)


def _usage_gb(path: Path) -> tuple[float | None, float | None, float | None]:
    try:
        u = shutil.disk_usage(path)
        return (
            round(u.total / 1e9, 1),
            round(u.free / 1e9, 1),
            round(u.used / 1e9, 1),
        )
    except OSError:
        return None, None, None


def is_extra_disk_mounted(primary_probe: Path | None = None) -> bool:
    """Return True iff the extra storage mount is a distinct writable filesystem."""
    extra = extra_mount_root()
    if not extra.is_dir() or not os.access(extra, os.W_OK):
        return False
    if os.environ.get("AIW_ALLOW_SAME_DEV_EXTRA") == "1":
        return True
    ref = primary_probe if (primary_probe is not None and primary_probe.exists()) else Path("/")
    try:
        return os.stat(extra).st_dev != os.stat(ref).st_dev
    except OSError:
        return False


def list_storage_disks(primary_probe: Path | None = None) -> list[dict]:
    """Return metadata and live free space for primary and extra model disks."""
    ref = primary_probe if (primary_probe is not None and primary_probe.exists()) else Path("/")
    p_total, p_free, p_used = _usage_gb(ref)

    extra = extra_mount_root()
    extra_ok = is_extra_disk_mounted(primary_probe)
    if extra_ok:
        e_total, e_free, e_used = _usage_gb(extra)
        e_reason = None
    else:
        e_total = e_free = e_used = None
        e_reason = "Дополнительный диск не смонтирован"

    return [
        {
            "id": "primary",
            "label": "Основной NVMe (WD)",
            "mount": "/",
            "total_gb": p_total,
            "free_gb": p_free,
            "used_gb": p_used,
            "available": p_free is not None,
            "reason": None if p_free is not None else "Основной диск недоступен",
        },
        {
            "id": "extra",
            "label": "Доп. NVMe",
            "mount": str(extra),
            "total_gb": e_total,
            "free_gb": e_free,
            "used_gb": e_used,
            "available": extra_ok,
            "reason": e_reason,
        },
    ]


def disk_free_gb_for(
    storage: StorageDiskId = "primary", primary_probe: Path | None = None
) -> float | None:
    """Return free gigabytes (decimal GB) for the requested storage disk."""
    if storage == "extra":
        if not is_extra_disk_mounted(primary_probe):
            return None
        return _usage_gb(extra_mount_root())[1]
    ref = primary_probe if (primary_probe is not None and primary_probe.exists()) else Path("/")
    return _usage_gb(ref)[1]


def require_extra_disk(primary_probe: Path | None = None) -> Path:
    """Return extra mount root or raise ValueError if it is not mounted/writable."""
    extra = extra_mount_root()
    if not is_extra_disk_mounted(primary_probe):
        raise ValueError(f"Дополнительный диск ({extra}) не смонтирован или недоступен для записи")
    return extra
