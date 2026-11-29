"""Wave 1 compatibility re-exports for the legacy ``nika.testing`` path.

New eval code should import shared fixtures from :mod:`nika.eval.fixtures`.
Wave 2 will move test-only helpers to ``tests/support.py`` and remove this shim.
"""

from .eval.fixtures import (
    InMemoryFeishuDocStore,
    LocalPocketContractServer,
    init_git_repo,
)

__all__ = [
    "InMemoryFeishuDocStore",
    "LocalPocketContractServer",
    "init_git_repo",
]
