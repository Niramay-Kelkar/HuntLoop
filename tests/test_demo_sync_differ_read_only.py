"""
Static guard: scripts/demo_sync_differ.py must have no write path.

This test never connects to anything. It reads the differ as TEXT and
fails if a data-changing SQL keyword, a transaction-commit call, or a
flag that could relax the read-only session setting appears anywhere in
it - including in a comment or a docstring, deliberately: a differ whose
own prose contains the word is a differ someone can edit into a writer
without this test noticing.

The companion check is that the script forces
default_transaction_read_only=on on both connections and verifies it
before querying; that is asserted here too, so the guard cannot be
removed without a test failure.
"""
import re
from pathlib import Path

import pytest

DIFFER = Path(__file__).resolve().parents[1] / "scripts" / "demo_sync_differ.py"

# Word-boundary matched, case-insensitive. `create_engine` and
# `created_at` do not match `\bcreate\b` / `\bcreated\b` style patterns
# because an underscore is a word character, which is why the bare
# keyword forms below are safe to forbid outright.
FORBIDDEN_KEYWORDS = (
    "insert",
    "update",
    "delete",
    "truncate",
    "drop",
    "alter",
    "upsert",
    "merge",
    "grant",
    "revoke",
    "vacuum",
    "reindex",
    "copy",
    "create",
    "commit",
    "nextval",
    "setval",
    "bulk_insert_mappings",
    "add_all",
)

# Substrings that would defeat the read-only guarantee even without a
# write keyword.
FORBIDDEN_SUBSTRINGS = (
    "default_transaction_read_only=off",
    "read_only=off",
    "autocommit",
    "session.add",
    "engine.begin",
)


@pytest.fixture(scope="module")
def differ_text() -> str:
    assert DIFFER.exists(), f"{DIFFER} is missing"
    return DIFFER.read_text()


@pytest.mark.parametrize("keyword", FORBIDDEN_KEYWORDS)
def test_no_write_keyword_anywhere(differ_text: str, keyword: str) -> None:
    hits = [
        (i + 1, line.strip())
        for i, line in enumerate(differ_text.splitlines())
        if re.search(rf"\b{keyword}\b", line, re.IGNORECASE)
    ]
    assert not hits, (
        f"scripts/demo_sync_differ.py must contain no write path, but the keyword "
        f"{keyword!r} appears at: {hits[:5]}"
    )


@pytest.mark.parametrize("needle", FORBIDDEN_SUBSTRINGS)
def test_no_read_only_escape_hatch(differ_text: str, needle: str) -> None:
    assert needle.lower() not in differ_text.lower(), (
        f"scripts/demo_sync_differ.py contains {needle!r}, which could relax or "
        f"bypass its read-only guarantee."
    )


def test_forces_read_only_on_every_connection(differ_text: str) -> None:
    assert differ_text.count("default_transaction_read_only=on") >= 1
    assert "SHOW default_transaction_read_only" in differ_text
    assert "_assert_read_only" in differ_text


def test_refuses_when_source_and_target_are_the_same_database(differ_text: str) -> None:
    assert "same host, port and database" in differ_text
    assert "_identity(source_url) == _identity(target_url)" in differ_text


def test_never_prints_a_full_connection_url(differ_text: str) -> None:
    """Only the host/port/database label helper may reach a print()."""
    assert "_safe_label" in differ_text
    for var in ("source_url", "target_url"):
        bad = [
            (i + 1, line.strip())
            for i, line in enumerate(differ_text.splitlines())
            if "print(" in line and var in line and "_safe_label" not in line
        ]
        assert not bad, f"{var} may be printed at {bad}"


def test_reads_the_builder_predicates_rather_than_restating_them(differ_text: str) -> None:
    assert "import build_demo_dataset as builder" in differ_text
    assert "builder.PER_COMPANY_CAP" in differ_text
    assert "builder.ATS_PLATFORMS" in differ_text
    assert "inspect.getsource(builder._select_sample_postings)" in differ_text
