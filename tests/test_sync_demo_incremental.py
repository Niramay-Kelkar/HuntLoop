"""
Tests for scripts/sync_demo_incremental.py.

Source and target are two throwaway schemas created for this module and
dropped afterwards (same mechanism, and the same never-include-public
rule, as tests/conftest.py). Nothing here reads TARGET_DATABASE_URL* or
contacts a remote database.
"""
import inspect
import json
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from huntloop.db_models import (
    Base,
    Company,
    DemoMeta,
    Feedback,
    FeedbackCategory,
    JobLocation,
    JobMetadata,
    JobPosting,
    JobSource,
    ResumeSkillMatch,
    ResumeVersion,
)
from huntloop.demo_data_guard import DEMO_FICTIONAL_RESUME_PATH
from huntloop.settings import DATABASE_URL

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import build_demo_dataset as builder  # noqa: E402
import sync_demo_incremental as sync  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0)
HUGE_MB = 10**9  # pg_database_size() is the whole shared dev server's database


@pytest.fixture(scope="module")
def schema_urls():
    urls = {}
    admin = create_engine(DATABASE_URL)
    names = {role: f"pytest_sync_{role}_{uuid.uuid4().hex[:8]}" for role in ("src", "tgt")}
    try:
        for role, schema in names.items():
            with admin.begin() as conn:
                conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            sep = "&" if "?" in DATABASE_URL else "?"
            urls[role] = f"{DATABASE_URL}{sep}options=-csearch_path={schema}"
            engine = create_engine(urls[role])
            Base.metadata.create_all(engine)
            with engine.begin() as conn:
                assert conn.execute(text("SELECT current_schema()")).scalar_one() == schema
                conn.execute(text("CREATE TABLE alembic_version (version_num varchar(32) NOT NULL)"))
            engine.dispose()
        yield urls
    finally:
        with admin.begin() as conn:
            for schema in names.values():
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


class World:
    """A source and a target, plus the read-only engines the tool uses."""

    def __init__(self, urls, manifest_dir):
        self.urls = urls
        self.manifest_dir = manifest_dir
        self.src_admin = create_engine(urls["src"])
        self.tgt_admin = create_engine(urls["tgt"])
        self.src = sync.make_source_engine(urls["src"])
        self.tgt = sync.make_target_engine(urls["tgt"], read_only=True)
        self.write = sync.make_target_engine(urls["tgt"], read_only=False)
        self.statements: list[str] = []
        for engine in (self.tgt, self.write):
            event.listen(engine, "before_cursor_execute", self._record)

    def _record(self, conn, cursor, statement, *_):
        self.statements.append(statement)

    def run(self, **opts):
        opts.setdefault("max_size_mb", HUGE_MB)
        return sync.run(self.src, self.tgt, lambda: self.write, sync.Options(**opts),
                        manifest_dir=self.manifest_dir, sleep=lambda _s: None)

    def commit(self, **opts):
        return self.run(commit=True, rollback_point="before-sync", **opts)

    def counts(self) -> dict[str, int]:
        with self.tgt_admin.connect() as conn:
            return {t.name: conn.execute(text(f"SELECT count(*) FROM {t.name}")).scalar_one()
                    for t in Base.metadata.sorted_tables}

    def scalar(self, sql, **params):
        with self.tgt_admin.connect() as conn:
            return conn.execute(text(sql), params).scalar_one()

    def execute(self, sql, **params):
        with self.tgt_admin.begin() as conn:
            conn.execute(text(sql), params)

    def add_source(self, *rows):
        with Session(self.src_admin) as s:
            s.add_all(rows)
            s.commit()

    def close(self):
        for engine in (self.src, self.tgt, self.write):
            engine.dispose()
        for engine in (self.src_admin, self.tgt_admin):
            with engine.begin() as conn:
                for table in reversed(Base.metadata.sorted_tables):
                    conn.execute(table.delete())
                conn.execute(text("DELETE FROM alembic_version"))
            engine.dispose()


def posting(n, company_id=1, age_days=1, **kw):
    url = kw.pop("job_url", f"https://example.com/{company_id}/{n}")
    values = dict(
        gh_job_id=f"{company_id}-{n}", job_title=f"Engineer {n}", job_url=url,
        department="Eng", department_category="Engineering", employment_type="Full-time",
        job_description="SECRET-POSTING-TEXT", date_posted=(NOW - timedelta(days=age_days)).replace(tzinfo=None),
        scraped_at=NOW - timedelta(days=age_days, hours=-1), embedding=[0.25] * 384,
        matched_skills=["REAL-SKILL"], missing_skills=["REAL-GAP"], is_relevant=True,
        company_id=company_id, source_id=1,
        locations=[JobLocation(location_name="SF"), JobLocation(location_name="NYC", location_country="United States")],
    )
    values.update(kw)
    return JobPosting(**values)


@pytest.fixture()
def world(schema_urls, tmp_path):
    w = World(schema_urls, tmp_path / "backups")
    with Session(w.src_admin) as s:
        s.add_all([Company(id=1, name="acme"), Company(id=2, name="globex"), JobSource(id=1, name="lever_api")])
        s.flush()
        fresh = [posting(n, company_id=c) for c in (1, 2) for n in range(3)]
        s.add_all(fresh + [
            posting(50, age_days=45),                      # outside the window
            posting(51, is_relevant=False),                # not eligible
            posting(52, embedding=None),                   # not eligible
            posting(53, job_url="https://example.com/old"),  # already on the target
        ])
        s.flush()
        s.add_all([JobMetadata(job_id=p.id, metadata_json={"k": i}) for i, p in enumerate(fresh)])
        s.commit()
    with Session(w.tgt_admin) as s:
        # Deliberately different ids from the source.
        s.add_all([Company(id=71, name="globex"), Company(id=72, name="acme"), JobSource(id=81, name="lever_api")])
        s.flush()
        s.add(posting(53, company_id=72, source_id=81, job_url="https://example.com/old", job_title="Old title"))
        resume = ResumeVersion(version_number=1, file_path=DEMO_FICTIONAL_RESUME_PATH, is_active=True,
                               extracted_text="fictional")
        s.add_all([resume, Feedback(category=FeedbackCategory.BUG, raw_text="visitor words")])
        s.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": sync.repo_head()})
        s.commit()
    yield w
    w.close()


EXPECTED_ADDED = {"job_postings": 6, "job_locations": 12, "job_metadata": 6, "demo_meta": 1}


# ---------------------------- behaviour ---------------------------- #

def test_dry_run_writes_nothing(world, capsys):
    before = world.counts()
    assert world.run() is None
    out = capsys.readouterr().out
    assert world.counts() == before
    assert not world.manifest_dir.exists()
    assert "DRY RUN: nothing was written" in out
    assert re.search(r"job_postings\s+6\n", out) and re.search(r"job_locations\s+12\n", out)
    assert "already on the target : 1" in out
    assert "SECRET-POSTING-TEXT" not in out
    assert all(s.lstrip().startswith("SELECT") for s in world.statements)


def test_commit_adds_exactly_the_expected_rows_and_maps_names(world):
    before = world.counts()
    manifest = world.commit()
    after = world.counts()
    assert {t: after[t] - before[t] for t in after if after[t] != before[t]} == EXPECTED_ADDED
    assert world.scalar("SELECT count(*) FROM job_postings jp JOIN companies c ON c.id = jp.company_id "
                        "WHERE jp.job_url LIKE 'https://example.com/1/%' AND c.name = 'acme'") == 3
    assert world.scalar("SELECT job_title FROM job_postings WHERE job_url = 'https://example.com/old'") == "Old title"

    data = json.loads(manifest.path.read_text())
    assert set(data) == {"counts", "inserted_job_urls"}
    assert data["counts"] == EXPECTED_ADDED
    assert sorted(data["inserted_job_urls"]) == [f"https://example.com/{c}/{n}" for c in (1, 2) for n in range(3)]
    assert re.fullmatch(r"demo-sync-\d{8}T\d{6}Z\.json", manifest.path.name)
    assert [p.name for p in world.manifest_dir.iterdir()] == [manifest.path.name]


def test_second_run_adds_nothing(world, capsys):
    world.commit()
    after_first = world.counts()
    assert world.commit() is None
    assert world.counts() == after_first
    assert "Nothing to add" in capsys.readouterr().out


def test_second_run_adds_nothing_when_a_company_exceeds_the_cap(world):
    world.commit(cap=2)
    after_first = world.counts()
    assert after_first["job_postings"] == 1 + 4
    assert world.commit(cap=2) is None
    assert world.counts() == after_first


def test_conflicting_posting_gets_no_second_set_of_children(world, monkeypatch):
    """A posting that appears on the target between the plan and the
    write must not gain duplicate children."""
    real_read_chunk = sync.read_chunk

    def racing_read_chunk(*args):
        rows = real_read_chunk(*args)
        world.execute("INSERT INTO job_postings (job_title, job_url, company_id, source_id) "
                      "VALUES ('raced', 'https://example.com/1/0', 72, 81)")
        return rows

    monkeypatch.setattr(sync, "read_chunk", racing_read_chunk)
    manifest = world.commit()
    assert manifest.counts == {**EXPECTED_ADDED, "job_postings": 5, "job_locations": 10, "job_metadata": 5}
    assert world.scalar("SELECT count(*) FROM job_locations l JOIN job_postings p ON p.id = l.job_id "
                        "WHERE p.job_url = 'https://example.com/1/0'") == 0


def test_dates_are_real_and_skill_columns_are_sql_null(world):
    world.commit()
    with world.src_admin.connect() as s, world.tgt_admin.connect() as t:
        sql = text("SELECT date_posted, scraped_at, embedding::text, is_active, gh_job_id "
                   "FROM job_postings WHERE job_url = 'https://example.com/2/1'")
        assert s.execute(sql).one() == t.execute(sql).one()
    # IS NULL in SQL, not an ORM None, which a JSON null would also give.
    assert world.scalar("SELECT count(*) FROM job_postings WHERE job_url <> 'https://example.com/old' "
                        "AND (matched_skills IS NOT NULL OR missing_skills IS NOT NULL)") == 0


def test_scraped_at_keeps_its_instant_when_the_source_column_has_no_time_zone(world):
    """The real local column is a timestamp without time zone in the
    server's own zone, while the demo's is timestamptz and its sessions
    run in GMT. Passing the bare value through would shift it by hours."""
    alter = "ALTER TABLE job_postings ALTER COLUMN scraped_at TYPE {} USING scraped_at AT TIME ZONE 'America/New_York'"
    with world.src_admin.begin() as conn:
        conn.execute(text(alter.format("timestamp")))
    for engine, zone in ((world.src, "America/New_York"), (world.write, "GMT")):
        @event.listens_for(engine, "connect")
        def set_zone(dbapi_conn, _record, zone=zone):
            with dbapi_conn.cursor() as cur:
                cur.execute(f"SET TIME ZONE '{zone}'")
            dbapi_conn.commit()

        engine.dispose()
    try:
        world.commit()
        assert world.scalar("SELECT scraped_at FROM job_postings WHERE job_url = 'https://example.com/1/0'") \
            == NOW - timedelta(days=1, hours=-1)
    finally:
        with world.src_admin.begin() as conn:
            conn.execute(text(alter.format("timestamptz")))


def test_failure_inside_a_chunk_rolls_it_back_and_a_rerun_resumes(world, monkeypatch):
    monkeypatch.setattr(sync._batches, "__defaults__", (2,))
    seen = {"metadata": 0}

    def fail_on_second_chunk(conn, cursor, statement, *_):
        if statement.startswith("INSERT INTO job_metadata"):
            seen["metadata"] += 1
            if seen["metadata"] == 2:
                raise RuntimeError("boom")

    event.listen(world.write, "before_cursor_execute", fail_on_second_chunk)
    with pytest.raises(RuntimeError, match="boom"):
        world.commit()
    event.remove(world.write, "before_cursor_execute", fail_on_second_chunk)

    partial = world.counts()
    assert (partial["job_postings"], partial["job_locations"], partial["job_metadata"]) == (3, 2 + 4, 2)
    assert partial["demo_meta"] == 0
    (manifest_file,) = world.manifest_dir.iterdir()
    assert json.loads(manifest_file.read_text())["counts"]["job_postings"] == 2

    manifest_file.unlink()  # the two runs can share a one-second timestamp
    world.commit()
    final = world.counts()
    assert (final["job_postings"], final["job_locations"], final["job_metadata"], final["demo_meta"]) == (7, 14, 6, 1)
    assert world.scalar("SELECT count(*) FROM job_postings p WHERE NOT EXISTS "
                        "(SELECT 1 FROM job_locations l WHERE l.job_id = p.id)") == 0


@pytest.mark.parametrize("saved_before_drop", [False, True])
def test_dropped_connection_is_retried(world, monkeypatch, saved_before_drop):
    """Including the awkward case where the chunk was saved and only the
    acknowledgement was lost: the rows still have to be reported."""
    real, calls = sync.write_chunk, []

    def flaky(conn, rows, **kw):
        calls.append(1)
        if len(calls) == 1:
            if saved_before_drop:
                real(conn, rows, **kw)
                conn.commit()
            raise OperationalError("x", {}, Exception("SSL connection has been closed"))
        return real(conn, rows, **kw)

    monkeypatch.setattr(sync, "write_chunk", flaky)
    manifest = world.commit()
    assert manifest.counts == EXPECTED_ADDED
    assert len(manifest.job_urls) == 6
    after = world.counts()
    assert (after["job_postings"], after["job_locations"], after["job_metadata"], after["demo_meta"]) == (7, 14, 6, 1)


def test_retry_gives_up_eventually(world, monkeypatch):
    def always_down(*_a, **_k):
        raise OperationalError("x", {}, Exception("down"))

    monkeypatch.setattr(sync, "write_chunk", always_down)
    with pytest.raises(OperationalError):
        world.commit()
    assert world.counts()["job_postings"] == 1


# ------------------------------ aborts ----------------------------- #

def _assert_aborts(world, match, **opts):
    before = world.counts()
    with pytest.raises(SystemExit, match=match):
        world.commit(**opts)
    assert world.counts() == before
    assert not world.manifest_dir.exists()


def test_aborts_on_same_database(world):
    world.src = world.tgt
    _assert_aborts(world, "same database")


def test_aborts_on_same_url(tmp_path, monkeypatch):
    env = tmp_path / "env"
    env.write_text('SOURCE_DATABASE_URL="postgresql://a:pw1@h:5432/d"\n'
                   'TARGET_DATABASE_URL_DIRECT="postgresql://b:pw2@h:5432/d"\n')
    monkeypatch.delenv("TARGET_DATABASE_URL_SYNC", raising=False)
    with pytest.raises(SystemExit, match="same host, port and database"):
        sync.main(["--env-file", str(env)])


def test_sync_url_is_preferred_over_direct(tmp_path):
    env = tmp_path / "env"
    env.write_text('SOURCE_DATABASE_URL="postgresql://h/a"\nTARGET_DATABASE_URL_DIRECT="postgresql://h/b"\n'
                   'TARGET_DATABASE_URL_SYNC="postgresql://h/c"\n')
    assert sync.resolve_urls(str(env))[1:] == ("postgresql://h/c", "TARGET_DATABASE_URL_SYNC")


def test_aborts_on_wrong_alembic_revision(world):
    world.execute("UPDATE alembic_version SET version_num = 'stale'")
    _assert_aborts(world, "Alembic revision")


def test_aborts_over_the_size_cap(world):
    _assert_aborts(world, "--max-size-mb", max_size_mb=1)


def test_aborts_over_max_new(world):
    _assert_aborts(world, "--max-new", max_new=5)


def test_aborts_when_a_new_company_is_needed(world):
    world.add_source(Company(id=3, name="brand-new-co"), posting(1, company_id=3))
    _assert_aborts(world, "missing: brand-new-co")


def test_aborts_when_a_new_source_is_needed(world):
    world.add_source(JobSource(id=2, name="gem_api"), posting(9, source_id=2))
    _assert_aborts(world, "missing: gem_api")


def test_aborts_on_skill_matches_for_a_real_resume_only(world):
    with Session(world.tgt_admin) as s:
        job_id = s.query(JobPosting.id).scalar()
        demo_id = s.query(ResumeVersion.id).scalar()
        s.add(ResumeSkillMatch(job_posting_id=job_id, resume_version_id=demo_id, matched_skills=["x"]))
        s.commit()
    assert world.run() is None  # the demo resume's own matches are fine

    with Session(world.tgt_admin) as s:
        real = ResumeVersion(version_number=2, file_path="data/resumes/real.pdf", extracted_text="t")
        s.add(real)
        s.flush()
        s.add(ResumeSkillMatch(job_posting_id=job_id, resume_version_id=real.id, matched_skills=["x"]))
        s.commit()
    _assert_aborts(world, "other than the demo one: 1")


@pytest.mark.parametrize("name", [None, "", "  "])
def test_commit_needs_a_rollback_point(world, name):
    before = world.counts()
    with pytest.raises(SystemExit, match="Create a Neon branch"):
        world.run(commit=True, rollback_point=name)
    assert world.counts() == before
    assert world.statements == []


def test_main_refuses_commit_without_rollback_point_before_reading_any_url(tmp_path):
    with pytest.raises(SystemExit, match="--confirm-rollback-point"):
        sync.main(["--commit", "--env-file", str(tmp_path / "missing")])


def test_database_errors_do_not_leak_row_content_or_urls(tmp_path, monkeypatch, capsys):
    env = tmp_path / "env"
    env.write_text('SOURCE_DATABASE_URL="not a url with hunter2"\nTARGET_DATABASE_URL_SYNC="postgresql://h/c"\n')
    with pytest.raises(SystemExit) as exc:
        sync.main(["--env-file", str(env)])
    assert "hunter2" not in str(exc.value) + capsys.readouterr().out


# ------------------------ statement guarantees ---------------------- #

def test_only_selects_and_allowed_inserts_are_issued(world):
    world.commit()
    inserted = set()
    for statement in world.statements:
        if statement.lstrip().startswith("SELECT"):
            continue
        match = re.match(r"INSERT INTO (\w+) \(", statement)
        assert match, f"unexpected statement: {statement[:60]}"
        assert "ON CONFLICT" in statement and "DO NOTHING" in statement
        assert "matched_skills" not in statement and "missing_skills" not in statement
        inserted.add(match.group(1))
    assert inserted == {"job_postings", "job_locations", "job_metadata", "demo_meta"}


@pytest.mark.parametrize("statement", [
    "DELETE FROM job_postings", "UPDATE job_postings SET job_title = 'x'", "TRUNCATE demo_meta",
    "DROP TABLE demo_meta", "INSERT INTO feedback (id) VALUES (1) ON CONFLICT DO NOTHING",
    "INSERT INTO demo_meta (snapshot_date) VALUES (now())",
    "INSERT INTO job_postings (id) VALUES (1) ON CONFLICT (id) DO UPDATE SET id = 2",
])
def test_the_listener_blocks_everything_else(world, statement):
    before = world.counts()
    with world.write.connect() as conn, pytest.raises(RuntimeError, match="Blocked"):
        conn.execute(text(statement))
    assert world.counts() == before


def test_read_engines_really_are_read_only(world):
    for engine in (world.src, world.tgt):
        with engine.connect() as conn:
            assert conn.execute(text("SELECT current_setting('transaction_read_only')")).scalar_one() == "on"


def test_posting_columns_match_the_builder_except_the_two_deliberate_exceptions():
    copied = set(re.findall(r'"(\w+)": p\.\w+', inspect.getsource(builder._copy_postings)))
    assert copied  # the pattern still finds the builder's dict
    assert set(sync.POSTING_COLUMNS) == copied - {"matched_skills", "missing_skills"} | {"scraped_at"}


# --------------------------- static checks -------------------------- #

FORBIDDEN = (
    r"\bdelete\b", r"\bupdate\b", r"\btruncate\b", r"\bdrop\b", r"\balter\b", r"\bcopy\b", r"\bmerge\b",
    r"\bgrant\b", r"\brevoke\b", r"\bvacuum\b", r"\breindex\b", r"\bsetval\b", r"\bnextval\b",
    r"\bcreate\s+(or\s+replace|unique|temp|table|index|schema|extension|role|user|view|type|sequence|function)",
    r"do_update", r"bulk_", r"\badd_all\b", r"session", r"copy_expert", r"\.cursor\(", r"exec_driver_sql",
    r"read_only=off",
)
ALLOWED_INSERT_MODELS = {"JobPosting", "JobLocation", "JobMetadata", "DemoMeta"}
OWNED_OR_DERIVED = (
    "resume_deep_dives", "feedback", "job_applications", "resume_versions", "resume_skill_matches",
    "job_skills", "resume_ats_reports", "company_research", "sponsor_fiscal_year_aggregates",
    "sponsor_overall_aggregates", "tavily_usage", "modal_usage", "resend_usage", "knock_usage",
    "budget_alert_state",
)


def static_problems(source: str) -> list[str]:
    problems = [p for p in FORBIDDEN if re.search(p, source, re.IGNORECASE)]
    problems += [m for m in re.findall(r"\b(?:pg_)?insert\((\w*)", source) if m not in ALLOWED_INSERT_MODELS]
    # Raw SQL never inserts: the one permitted mention builds the allow-list pattern.
    raw = re.findall(r"insert\s+into\s+\S+", source, re.IGNORECASE)
    problems += [m for m in raw if not m.startswith('INSERT INTO (?:"')]
    for table in OWNED_OR_DERIVED:
        for line in source.splitlines():
            if re.search(rf"\b{table}\b", line) and "SELECT count(*) FROM" not in line:
                problems.append(f"{table}: {line.strip()}")
    return problems


def test_script_text_has_no_forbidden_statement():
    assert static_problems((SCRIPTS / "sync_demo_incremental.py").read_text()) == []


@pytest.mark.parametrize("bad", [
    'text("DELETE FROM job_postings")', 'text("update job_postings set x = 1")', 'text("TRUNCATE t")',
    'text("CREATE TABLE x (id int)")', 'text("COPY t FROM STDIN")', "pg_insert(Feedback).values()",
    'text("INSERT INTO companies (name) VALUES (1)")', 'text("SELECT raw_text FROM feedback")',
    ".on_conflict_do_update()",
])
def test_the_static_check_catches_a_bad_edit(bad):
    assert static_problems(bad)
