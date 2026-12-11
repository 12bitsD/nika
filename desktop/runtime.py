from __future__ import annotations

import multiprocessing
import sys
from pathlib import Path

from nika.cli import main as nika_main


def _repo_root() -> Path:
    frozen_root = getattr(sys, "_MEIPASS", "")
    if frozen_root:
        return Path(frozen_root)
    return Path(__file__).resolve().parents[1]


def run() -> None:
    sys.argv = [
        sys.argv[0],
        "serve",
        "--repo-root",
        str(_repo_root()),
        *sys.argv[1:],
    ]
    nika_main()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    run()
