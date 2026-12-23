"""Tests for pinned dependencies and made-up test data hygiene (TEST-01, TEST-02)."""

import re
import tomllib
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = BACKEND_DIR / "tests"


def test_test_02_dependencies_are_pinned_and_locked() -> None:
    pyproject = tomllib.loads(
        (BACKEND_DIR / "pyproject.toml").read_text(encoding="utf-8")
    )
    deps: list[str] = list(pyproject["project"]["dependencies"])
    dev_deps: list[str] = list(pyproject["dependency-groups"]["dev"])

    assert deps, "runtime dependencies must not be empty"
    for spec in deps + dev_deps:
        assert "==" in spec, f"unpinned dependency: {spec}"
    assert (BACKEND_DIR / "uv.lock").is_file()


def test_test_01_tests_use_made_up_phone_numbers_only() -> None:
    phone_pattern = re.compile(r"\b01[3-9]\d{8}\b")
    for test_file in TESTS_DIR.glob("test_*.py"):
        content = test_file.read_text(encoding="utf-8")
        for match in phone_pattern.findall(content):
            assert match[3:6] == "000", (
                f"non-synthetic phone number {match} in {test_file.name}"
            )
