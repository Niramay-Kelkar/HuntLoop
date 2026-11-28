"""
Tests for huntloop.demo_data_guard - the refusal that stops a
destructive demo rebuild from deleting data that real visitors of the
public demo created.

Everything here runs against the isolated throwaway schema from
tests/conftest.py, or against plain mocks. Nothing in this file opens a
connection to Neon, reads TARGET_DATABASE_URL, or invokes
build_demo_dataset.py / deploy_demo_data.py as a program - the builder
module is imported so its text and its main() wiring can be inspected,
and the one destructive function it owns is never called with a session
that has anything in it worth keeping.
"""
import ast
import importlib.util
import inspect
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

from huntloop import demo_data_guard
from huntloop.db_models import (
    Company,
    DeepDiveStatus,
    Feedback,
    FeedbackCategory,
    JobApplication,
    JobPosting,
    JobSource,
    ResumeDeepDive,
    ResumeVersion,
)
from huntloop.demo_data_guard import (
    BLOCKING_OWNED_TABLES,
    CASCADE_CHAINS,
    CLEARED_TABLES,
    DEMO_FICTIONAL_RESUME_PATH,
    OVERRIDE_FLAG,
    OwnedDataCheckFailed,
    count_owned_rows,
    refuse_if_target_has_owned_data,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

# Deliberately distinctive strings. If any of these ever turns up in a
# guard message, the guard leaked row content.
SECRET_FEEDBACK_TEXT = "SENTINEL-visitor-wrote-this-feedback-body"
SECRET_RESUME_TEXT = "SENTINEL-this-is-a-real-persons-resume-text"
SECRET_SUMMARY_TEXT = "SENTINEL-deep-dive-result-summary"


def _load_script(name: str):
    """scripts/ is not an importable package - load by path, the same
    way the other script-level tests in this suite do."""
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# ----------------------------------------------------------------------
# Fakes, for the paths a real database cannot be made to take on demand
# ----------------------------------------------------------------------
class _FakeSavepoint:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _FakeSession:
    """Minimal stand-in: every count raises whatever it was given."""

    def __init__(self, error):
        self._error = error

    def begin_nested(self):
        return _FakeSavepoint()

    def execute(self, *_args, **_kwargs):
        raise self._error


class _MissingTableError(Exception):
    """Shaped like psycopg2's UndefinedTable: it carries the SQLSTATE."""

    pgcode = "42P01"


def _missing_table_exc():
    return ProgrammingError("SELECT count(*) FROM nope", {}, _MissingTableError())


# ----------------------------------------------------------------------
# Seeding helpers
# ----------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _empty_owned_tables(db_session):
    """Start every test in this file from a target with no owned rows.

    The isolated schema is shared for the whole session, so another test
    file may legitimately have left a feedback row or a resume version
    behind - and this file's whole subject is what happens at exactly
    zero versus one. Scoped to the four owned tables in the throwaway
    pytest schema; it never touches a real table in any database.
    """
    for owned in BLOCKING_OWNED_TABLES:
        db_session.execute(text(f"DELETE FROM {owned.table}"))
    db_session.commit()
    yield


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _seed_job_and_resume(db_session):
    """Parent rows for an owned row to hang off. Names are unique per
    call so leftovers from other test files cannot collide."""
    company = Company(name=_unique("acme"))
    source = JobSource(name=_unique("greenhouse_api"))
    db_session.add_all([company, source])
    db_session.commit()

    job = JobPosting(
        job_title="Backend Engineer",
        job_url=f"https://example.com/jobs/{_unique('backend')}",
        company_id=company.id,
        source_id=source.id,
    )
    resume = ResumeVersion(
        version_number=_next_resume_version(db_session),
        file_path=DEMO_FICTIONAL_RESUME_PATH,
        extracted_text="fictional demo resume text",
        is_active=True,
    )
    db_session.add_all([job, resume])
    db_session.commit()
    return company, job, resume


def _next_resume_version(db_session) -> int:
    """`resume_versions.version_number` is unique across the schema."""
    highest = db_session.execute(
        text("SELECT coalesce(max(version_number), 0) FROM resume_versions")
    ).scalar_one()
    return highest + 1


# ----------------------------------------------------------------------
# Refusals
# ----------------------------------------------------------------------
def test_refuses_when_resume_deep_dives_has_a_row(db_session):
    _company, job, resume = _seed_job_and_resume(db_session)
    db_session.add(
        ResumeDeepDive(
            job_posting_id=job.id,
            resume_version_id=resume.id,
            status=DeepDiveStatus.DONE,
            result={"version": "deep-dive-v1", "summary": SECRET_SUMMARY_TEXT, "fit_rating": "strong"},
        )
    )
    db_session.commit()

    with pytest.raises(SystemExit) as excinfo:
        refuse_if_target_has_owned_data(db_session)

    message = str(excinfo.value)
    assert "resume_deep_dives" in message
    assert "1 row(s)" in message
    assert SECRET_SUMMARY_TEXT not in message


def test_refuses_when_feedback_has_a_row(db_session):
    db_session.add(
        Feedback(
            category=FeedbackCategory.BUG,
            raw_text=SECRET_FEEDBACK_TEXT,
        )
    )
    db_session.commit()

    with pytest.raises(SystemExit) as excinfo:
        refuse_if_target_has_owned_data(db_session)

    message = str(excinfo.value)
    assert "feedback" in message
    assert SECRET_FEEDBACK_TEXT not in message


def test_refuses_when_a_real_resume_version_exists_but_not_for_the_fictional_one(db_session):
    """The builder writes exactly one resume row itself. That row must
    not trip the guard, or no demo target could ever be rebuilt - but a
    resume the builder did not write is somebody's real resume."""
    _seed_job_and_resume(db_session)  # fictional resume only

    counts = refuse_if_target_has_owned_data(db_session)
    assert counts["resume_versions"] == 0

    db_session.add(
        ResumeVersion(
            version_number=_next_resume_version(db_session),
            file_path="data/resumes/a_real_persons_resume.pdf",
            extracted_text=SECRET_RESUME_TEXT,
            is_active=False,
        )
    )
    db_session.commit()

    with pytest.raises(SystemExit) as excinfo:
        refuse_if_target_has_owned_data(db_session)

    message = str(excinfo.value)
    assert "resume_versions" in message
    assert SECRET_RESUME_TEXT not in message
    assert "a_real_persons_resume.pdf" not in message


def test_refuses_when_a_cascade_chain_reaches_an_owned_table(db_session):
    """A Deep-Dive and an application are reachable by ON DELETE CASCADE
    from companies and from job_postings, so clearing either of those
    destroys them even though the cascade is invisible in the DELETE
    list. The guard must count them before any of that runs."""
    _company, job, resume = _seed_job_and_resume(db_session)
    db_session.add_all(
        [
            ResumeDeepDive(
                job_posting_id=job.id,
                resume_version_id=resume.id,
                status=DeepDiveStatus.DONE,
                result={"version": "deep-dive-v1", "summary": SECRET_SUMMARY_TEXT},
            ),
            JobApplication(job_posting_id=job.id),
        ]
    )
    db_session.commit()

    with pytest.raises(SystemExit) as excinfo:
        refuse_if_target_has_owned_data(db_session)

    message = str(excinfo.value)
    assert "resume_deep_dives" in message
    assert "job_applications" in message

    # Nothing was deleted by the refusal.
    assert db_session.query(ResumeDeepDive).count() == 1
    assert db_session.query(JobApplication).count() == 1
    assert db_session.query(JobPosting).count() == 1


def test_every_owned_cascade_destination_is_actually_checked():
    """Structural: if a future migration adds a cascade from a cleared
    table into a table classified as owned, that table has to be in the
    blocking set or this fails."""
    checked = {owned.table for owned in BLOCKING_OWNED_TABLES}
    for chain, action, owned in CASCADE_CHAINS:
        if not owned:
            continue
        assert chain[0] in CLEARED_TABLES, f"{chain[0]} is not a cleared table"
        assert action in {"CASCADE", "SET NULL", "NO ACTION"}
        assert chain[-1] in checked, f"{chain[-1]} is reachable by cascade but never counted"


# ----------------------------------------------------------------------
# The allowed case: a target with no owned data behaves as before
# ----------------------------------------------------------------------
def test_allows_a_target_with_no_owned_data(db_session):
    _seed_job_and_resume(db_session)

    counts = refuse_if_target_has_owned_data(db_session)

    assert counts == {
        "resume_deep_dives": 0,
        "feedback": 0,
        "job_applications": 0,
        "resume_versions": 0,
    }
    # And the ordinary rebuild it guards still works on such a target.
    builder = _load_script("build_demo_dataset")
    builder._force_clear_target(db_session)
    assert db_session.query(JobPosting).count() == 0


def test_allows_a_completely_empty_target(db_session):
    assert refuse_if_target_has_owned_data(db_session) == {
        "resume_deep_dives": 0,
        "feedback": 0,
        "job_applications": 0,
        "resume_versions": 0,
    }


# ----------------------------------------------------------------------
# Missing tables, and failing closed
# ----------------------------------------------------------------------
def test_a_missing_table_counts_as_empty():
    session = _FakeSession(_missing_table_exc())

    counts = count_owned_rows(session)

    assert set(counts) == {owned.table for owned in BLOCKING_OWNED_TABLES}
    assert all(n == 0 for n in counts.values())
    # ... and therefore does not refuse.
    assert refuse_if_target_has_owned_data(session) == counts


@pytest.mark.parametrize(
    "error",
    [
        ProgrammingError("SELECT count(*) FROM feedback", {}, Exception("permission denied")),
        SQLAlchemyError("connection dropped mid-check"),
        RuntimeError("something nobody anticipated"),
    ],
    ids=["sql_error_without_missing_table_code", "generic_sqlalchemy_error", "non_sqlalchemy_error"],
)
def test_fails_closed_when_the_check_itself_raises(error):
    session = _FakeSession(error)

    with pytest.raises(OwnedDataCheckFailed):
        count_owned_rows(session)

    with pytest.raises(SystemExit) as excinfo:
        refuse_if_target_has_owned_data(session)
    assert "Refusing to delete anything" in str(excinfo.value)


# ----------------------------------------------------------------------
# The override
# ----------------------------------------------------------------------
def test_override_proceeds_but_prints_the_counts_and_no_content(db_session, caplog):
    _company, job, resume = _seed_job_and_resume(db_session)
    db_session.add_all(
        [
            ResumeDeepDive(
                job_posting_id=job.id,
                resume_version_id=resume.id,
                status=DeepDiveStatus.DONE,
                result={"version": "deep-dive-v1", "summary": SECRET_SUMMARY_TEXT},
            ),
            Feedback(category=FeedbackCategory.BUG, raw_text=SECRET_FEEDBACK_TEXT),
        ]
    )
    db_session.commit()

    with caplog.at_level("WARNING", logger="huntloop.demo_data_guard"):
        counts = refuse_if_target_has_owned_data(db_session, override=True)

    assert counts["resume_deep_dives"] == 1
    assert counts["feedback"] == 1

    logged = caplog.text
    assert OVERRIDE_FLAG in logged
    assert "resume_deep_dives: 1 row(s)" in logged
    assert "feedback: 1 row(s)" in logged
    assert SECRET_SUMMARY_TEXT not in logged
    assert SECRET_FEEDBACK_TEXT not in logged

    # The guard itself still deletes nothing - it only permits.
    assert db_session.query(ResumeDeepDive).count() == 1
    assert db_session.query(Feedback).count() == 1


def test_override_flag_name_is_long_and_unmistakable():
    assert OVERRIDE_FLAG == "--i-understand-this-deletes-visitor-data"


def test_no_guard_message_ever_selects_row_content():
    """The queries themselves only ever count. Nothing can leak content
    that was never selected."""
    for owned in BLOCKING_OWNED_TABLES:
        sql = demo_data_guard._count_sql(owned)
        assert sql.startswith("SELECT count(*) FROM ")
        assert "*" not in sql.split("FROM", 1)[1]


# ----------------------------------------------------------------------
# Wiring: the guard cannot be skipped
# ----------------------------------------------------------------------
def test_builder_main_guards_before_clearing():
    builder = _load_script("build_demo_dataset")
    source = inspect.getsource(builder.main)
    assert "refuse_if_target_has_owned_data(" in source
    assert source.index("refuse_if_target_has_owned_data(") < source.index("_force_clear_target(")


def test_builder_cleared_table_list_matches_the_guards_copy():
    """The guard's cascade analysis is written against CLEARED_TABLES.
    If the builder's own DELETE list drifts from it, the analysis is
    describing a different program."""
    builder = _load_script("build_demo_dataset")
    source = inspect.getsource(builder._force_clear_target)
    declared = [name for name in CLEARED_TABLES if f'"{name}"' in source]
    assert declared == list(CLEARED_TABLES)


def test_deploy_cannot_bypass_the_guard():
    """deploy_demo_data.py always passes --force. It must reach the
    destructive path only by running the builder (whose main() guards),
    must never clear anything itself, and must not invent the override."""
    deploy_path = REPO_ROOT / "scripts" / "deploy_demo_data.py"
    source = deploy_path.read_text()
    deploy = _load_script("deploy_demo_data")

    # It runs the builder as a subprocess, so the builder's guard runs.
    runner = inspect.getsource(deploy._run_build_demo_dataset)
    assert "build_demo_dataset.py" in runner
    assert "--force" in runner

    # It has no clear/delete path of its own.
    assert "_force_clear_target" not in source
    for statement in ("DELETE FROM", "TRUNCATE", "DROP TABLE"):
        assert statement not in source.upper()

    # The override is only ever forwarded from its own command line.
    assert f"command.append({demo_data_guard.OVERRIDE_FLAG!r})" not in source
    assert "command.append(OVERRIDE_FLAG)" in source
    assert "if override:" in source


# ----------------------------------------------------------------------
# Static guard against a future unguarded delete
# ----------------------------------------------------------------------
_DESTRUCTIVE_SQL = ("delete from", "truncate", "drop table")

# The one function allowed to contain destructive SQL for the target.
_ALLOWED_FUNCTIONS = {"_force_clear_target"}

_SCRIPTS_UNDER_STATIC_GUARD = (
    "build_demo_dataset.py",
    "deploy_demo_data.py",
    "sync_company_research_to_demo.py",
    "sync_company_display_names_to_demo.py",
)


def _docstring_node_ids(tree):
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = node.body[0] if node.body else None
            if (
                isinstance(doc, ast.Expr)
                and isinstance(doc.value, ast.Constant)
                and isinstance(doc.value.value, str)
            ):
                ids.add(id(doc.value))
    return ids


def _enclosing_function(tree, lineno):
    enclosing = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno <= lineno <= (node.end_lineno or node.lineno):
                if enclosing is None or node.lineno > enclosing.lineno:
                    enclosing = node
    return enclosing.name if enclosing else None


@pytest.mark.parametrize("script_name", _SCRIPTS_UNDER_STATIC_GUARD)
def test_no_destructive_sql_outside_the_guarded_function(script_name):
    """Reads the script as text (never runs it) and fails if destructive
    SQL for the target appears anywhere but the one guarded function, so
    a future edit cannot quietly add an unguarded delete.

    Comments and docstrings are excluded deliberately - this file and
    those scripts have to be able to describe the delete in prose.
    """
    path = REPO_ROOT / "scripts" / script_name
    tree = ast.parse(path.read_text())
    docstrings = _docstring_node_ids(tree)

    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in docstrings:
            continue
        lowered = node.value.lower()
        if not any(statement in lowered for statement in _DESTRUCTIVE_SQL):
            continue
        function = _enclosing_function(tree, node.lineno)
        if function not in _ALLOWED_FUNCTIONS:
            offenders.append(f"{script_name}:{node.lineno} in {function or '<module level>'}")

    assert not offenders, (
        "Destructive SQL found outside "
        + ", ".join(sorted(_ALLOWED_FUNCTIONS))
        + " - it would run without huntloop.demo_data_guard's check: "
        + "; ".join(offenders)
    )


def test_the_static_guard_would_catch_an_unguarded_delete(tmp_path):
    """The check above is only worth having if it actually fails on a
    bad edit, so prove it against a synthetic one."""
    script = tmp_path / "pretend_script.py"
    script.write_text(
        '"""A docstring mentioning DELETE FROM must not count."""\n'
        "def refresh(session):\n"
        '    session.execute(text("DELETE FROM job_postings"))\n'
    )
    tree = ast.parse(script.read_text())
    docstrings = _docstring_node_ids(tree)

    offenders = [
        _enclosing_function(tree, node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and any(statement in node.value.lower() for statement in _DESTRUCTIVE_SQL)
    ]

    assert offenders == ["refresh"]
