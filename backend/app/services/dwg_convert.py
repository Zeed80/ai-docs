"""DXF → DWG conversion via the LibreDWG ``dxf2dwg`` binary.

DXF is the master export format (written natively with ezdxf); DWG is a
closed format, so it is produced downstream by converting the DXF artifact.
LibreDWG's DWG *write* support is experimental — the conversion is
best-effort: callers get a typed error and should fall back to offering
the DXF artifact instead of failing the whole request.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import structlog

logger = structlog.get_logger()

_DXF2DWG_BINARY = "dxf2dwg"
_DWG2DXF_BINARY = "dwg2dxf"
_CONVERT_TIMEOUT_S = 60
# A DWG file smaller than this is a header stub, not a real drawing.
_MIN_DWG_SIZE_BYTES = 512
_MIN_DXF_SIZE_BYTES = 64


class DwgConversionError(Exception):
    """DXF<->DWG conversion failed or produced an implausible file."""


def dxf2dwg_available() -> bool:
    return shutil.which(_DXF2DWG_BINARY) is not None


def dwg2dxf_available() -> bool:
    return shutil.which(_DWG2DXF_BINARY) is not None


def convert_dxf_to_dwg(dxf_content: bytes) -> bytes:
    """Convert DXF bytes to DWG bytes. Raises DwgConversionError on failure."""
    if not dxf2dwg_available():
        raise DwgConversionError("Конвертер dxf2dwg недоступен в этой сборке")

    with tempfile.TemporaryDirectory(prefix="dxf2dwg-") as tmp:
        src = Path(tmp) / "in.dxf"
        dst = Path(tmp) / "out.dwg"
        src.write_bytes(dxf_content)
        try:
            proc = subprocess.run(
                [_DXF2DWG_BINARY, "-y", "-o", str(dst), str(src)],
                capture_output=True,
                timeout=_CONVERT_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise DwgConversionError("Конвертация DXF→DWG превысила лимит времени") from exc

        if proc.returncode != 0 or not dst.exists():
            stderr = proc.stderr.decode(errors="replace")[-500:]
            logger.warning("dxf2dwg_failed", returncode=proc.returncode, stderr=stderr)
            raise DwgConversionError("Не удалось сконвертировать DXF в DWG")

        data = dst.read_bytes()

    # LibreDWG DWG write is experimental: validate the result looks like a DWG
    # (magic "AC10xx" version string) and is not a truncated stub.
    if len(data) < _MIN_DWG_SIZE_BYTES or not data.startswith(b"AC10"):
        logger.warning("dxf2dwg_implausible_output", size=len(data), head=data[:6].hex())
        raise DwgConversionError("Конвертер вернул некорректный DWG-файл")

    return data


def convert_dwg_to_dxf(dwg_content: bytes) -> bytes:
    """Convert DWG bytes to DXF bytes via LibreDWG ``dwg2dxf``.

    Raises :class:`DwgConversionError` on missing binary, timeout, or invalid output.
    """
    if not dwg2dxf_available():
        raise DwgConversionError("Конвертер dwg2dxf недоступен в этой сборке")
    if len(dwg_content) < _MIN_DWG_SIZE_BYTES:
        raise DwgConversionError("DWG-файл пуст или повреждён")

    with tempfile.TemporaryDirectory(prefix="dwg2dxf-") as tmp:
        src = Path(tmp) / "in.dwg"
        dst = Path(tmp) / "out.dxf"
        src.write_bytes(dwg_content)
        try:
            proc = subprocess.run(
                [_DWG2DXF_BINARY, "-y", "-o", str(dst), str(src)],
                capture_output=True,
                timeout=_CONVERT_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise DwgConversionError("Конвертация DWG→DXF превысила лимит времени") from exc

        if proc.returncode != 0 or not dst.exists():
            stderr = proc.stderr.decode(errors="replace")[-500:]
            logger.warning("dwg2dxf_failed", returncode=proc.returncode, stderr=stderr)
            raise DwgConversionError("Не удалось сконвертировать DWG в DXF")

        data = dst.read_bytes()

    if len(data) < _MIN_DXF_SIZE_BYTES or (b"SECTION" not in data and b"EOF" not in data):
        logger.warning("dwg2dxf_implausible_output", size=len(data), head=data[:32].hex())
        raise DwgConversionError("Конвертер DWG→DXF вернул некорректный DXF")

    return data
