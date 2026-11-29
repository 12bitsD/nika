"""Compatibility entry point for the legacy stage-3 eval module path.

The implementation in :mod:`nika.eval.stage3` resolves
``Path(sys.executable).parent`` and runs
``[sys.executable, "-m", "pytest", "-q"]`` without machine-specific paths.
"""

from .eval.stage3 import run_stage3_evals

__all__ = ["run_stage3_evals"]
