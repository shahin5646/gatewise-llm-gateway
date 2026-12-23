"""Run all backend checks (tests, lint, format, type-check) in one command (TEST-02)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]

CHECKS: list[list[str]] = [
    [sys.executable, "-m", "pytest"],
    [sys.executable, "-m", "ruff", "check", "."],
    [sys.executable, "-m", "ruff", "format", "--check", "."],
    [sys.executable, "-m", "pyright"],
]


def main() -> int:
    """Run each check in order and stop on the first failure."""
    for cmd in CHECKS:
        print(f"==> Running: {' '.join(cmd)}")
        result = subprocess.run(cmd, cwd=BACKEND_DIR, check=False)
        if result.returncode != 0:
            return result.returncode
    print("All checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
