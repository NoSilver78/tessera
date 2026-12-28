"""Check the test references in the quality charter."""

import ast
import re
from pathlib import Path


def test_quality_invariants_reference_existing_tests() -> None:
    """Every test named in the invariants table exists under tests/."""
    tests_dir = Path(__file__).resolve().parent
    quality = (tests_dir.parent / "docs" / "QUALITY.md").read_text(encoding="utf-8")
    _, _, table = quality.partition("## Invarianten ⇄ Tests (R3)\n")
    table, _, _ = table.partition("\n## ")
    referenced = set(re.findall(r"`(test_\w+)`", table))
    assert referenced, "No test names found in the quality invariants table"

    defined = {
        node.name
        for path in tests_dir.rglob("test_*.py")
        for node in ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert not (missing := referenced - defined), sorted(missing)
