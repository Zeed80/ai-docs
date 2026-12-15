"""Unit tests for the cad-freecad-runner AST security gate."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_RUNNER_PATH = Path(__file__).resolve().parent / "runner.py"
_SPEC = importlib.util.spec_from_file_location("cad_freecad_runner_mod", _RUNNER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)
_ast_gate = _MOD._ast_gate


def test_valid_freecad_script_passes() -> None:
    code = """
import FreeCAD as App
import Part
import math

base = Part.makeCylinder(25.0, 40.0)
hole = Part.makeCylinder(10.0, 50.0, App.Vector(0, 0, -5))
r = math.sqrt(4.0)
result = base.cut(hole)
PART = {"name": "Втулка", "r": r}
"""
    assert _ast_gate(code) == []


@pytest.mark.parametrize(
    "bad_code",
    [
        "import os\nresult = None",
        "from socket import socket\nresult = None",
        "f = open('/etc/passwd')\nresult = None",
        "x = ().__class__.__bases__\nresult = None",
        "import FreeCAD as App\nApp.openDocument('/tmp/a.fcstd')",
        "import Part\nPart.read('/tmp/a.brep')",
        "import Part\ngetattr(Part, 'read')('/tmp/a.brep')",
        "m = __import__('os')\nresult = None",
        "eval('1+1')\nresult = None",
        "exec('x=1')\nresult = None",
    ],
)
def test_hostile_scripts_rejected(bad_code: str) -> None:
    errors = _ast_gate(bad_code)
    assert len(errors) >= 1, f"Expected AST gate to reject: {bad_code}"
