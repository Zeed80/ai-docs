"""Hermes-style parametric CAD API constructor backed by headless FreeCAD.

Instead of tracing noisy raster pixels with OpenCV morphology or forcing the
VLM through grammar-constrained JSON schemas, this package lets the VLM
engineer read the drawing at high resolution, author clean Python ``CadBuilder``
API calls (evaluated by a zero-``exec`` pure-AST interpreter), compile the
resulting ``FeatureTreeCandidate`` in FreeCAD/OpenCascade, and self-verify
against FreeCAD TechDraw orthographic projections and B-Rep measurements.
"""

from app.ai.cad_api_constructor.builder import (
    CadApiBuildResult,
    CadApiScriptError,
    CadBuilder,
    execute_cad_api_script,
    extract_python_code,
)
from app.ai.cad_api_constructor.pipeline import CadApiPipelineResult, run_cad_api_pipeline

__all__ = [
    "CadApiBuildResult",
    "CadApiPipelineResult",
    "CadApiScriptError",
    "CadBuilder",
    "execute_cad_api_script",
    "extract_python_code",
    "run_cad_api_pipeline",
]
