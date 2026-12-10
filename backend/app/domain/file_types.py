"""Which file extensions the system is willing to ingest.

There were two implementations of this rule and they disagreed. The upload
endpoint (app/api/documents.py) falls back to a built-in default set when the
``file_extension_allowlist`` table has no matching row; the e-mail ingest path
(app/tasks/ingest.py) did not, so on a deployment where that table is empty —
which is the live state — the SAME pdf was accepted when a person uploaded it
and quarantined when it arrived as an attachment. That silently defeated the
whole Ф6.1 automation: every emailed invoice went to quarantine and nothing
was ever recognised.

One definition, one fallback, both callers.
"""

from __future__ import annotations

DEFAULT_ALLOWED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".7z",
        ".bmp",
        ".brep",
        ".brp",
        ".bz2",
        ".cfg",
        ".cnc",
        ".csv",
        ".doc",
        ".docx",
        ".dwg",
        ".dxf",
        ".eml",
        ".fcstd",
        ".gcode",
        ".gif",
        ".glb",
        ".gltf",
        ".gz",
        ".htm",
        ".html",
        ".ifc",
        ".iges",
        ".igs",
        ".ini",
        ".iso",
        ".jpeg",
        ".jpg",
        ".json",
        ".log",
        ".md",
        ".mpf",
        ".msg",
        ".nc",
        ".obj",
        ".odp",
        ".ods",
        ".odt",
        ".parquet",
        ".pdf",
        ".ply",
        ".png",
        ".ppt",
        ".pptx",
        ".py",
        ".rar",
        ".rtf",
        ".sql",
        ".step",
        ".stl",
        ".stp",
        ".svg",
        ".tap",
        ".tar",
        ".tex",
        ".tgz",
        ".tif",
        ".tiff",
        ".toml",
        ".tsv",
        ".txt",
        ".webp",
        ".xls",
        ".xlsm",
        ".xlsx",
        ".xml",
        ".xz",
        ".yaml",
        ".yml",
        ".zip",
    }
)


def extension_of(filename: str | None) -> str:
    """Lowercase extension including the dot, or "" when there is none."""
    name = filename or ""
    return "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""


ARCHIVE_UNPACK_EXTENSIONS: frozenset[str] = frozenset(
    {".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz", ".7z"}
)

RASTER_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".gif"}
)

VECTORIZABLE_DRAWING_EXTENSIONS: frozenset[str] = RASTER_IMAGE_EXTENSIONS | frozenset({".pdf"})

TABULAR_SPEC_EXTENSIONS: frozenset[str] = frozenset(
    {".xlsx", ".xls", ".xlsm", ".ods", ".csv", ".tsv"}
)


def is_vectorizable_drawing_filename(filename: str | None) -> bool:
    """Return True when the file is a raster image or PDF eligible for CAD vectorization."""
    return extension_of(filename) in VECTORIZABLE_DRAWING_EXTENSIONS
