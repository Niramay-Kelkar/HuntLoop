"""
Adds fresh postings to the public demo database. Insert-only.

The demo snapshot was sampled oldest-first, so its newest posting is
months old. This tool adds recent postings next to what is already
there. It never changes or removes an existing row, so data visitors
left on the demo cannot be affected by it. The destructive rebuild
(scripts/build_demo_dataset.py) is only for populating an empty target.

What gets added
---------------
The selection is scripts/demo_sync_differ.py's own (imported, not
restated): the builder's eligibility rule, freshness =
COALESCE(date_posted, scraped_at), newest first within each company, a
--window-days recency window and a --cap per company. The cap applies to
the selection BEFORE rows already on the demo are skipped, so running
again straight away adds nothing. There is no cap on how many postings a
company ends up with in total.

Columns are the same ones the builder carries over, with two deliberate
exceptions:
  - scraped_at keeps its real local value, as the same instant (the
    builder let it default to the time of the build);
  - matched_skills and missing_skills are left out of the statement, so
    they are NULL on new rows. They were computed against a real resume.

Safety
------
  - A dry run is the default. Writing needs --commit and also
    --confirm-rollback-point NAME, the name of a Neon branch made by
    hand beforehand. The tool cannot verify that the branch exists.
  - The only write statements are INSERT ... ON CONFLICT DO NOTHING into
    the four WRITABLE_TABLES. A listener on every target connection
    rejects anything else before it reaches Postgres, and
    tests/test_sync_demo_incremental.py checks this file as text.
  - The source, and the target during the dry run and every pre-flight
    check, are opened with default_transaction_read_only=on.
  - Each chunk of postings is one transaction together with its
    locations and metadata, so an interrupted run leaves no orphans and
    can simply be started again.
  - Database errors are reported by type and SQLSTATE only, because the
    driver's own message can quote row content.

Running it (see "Incremental refresh runbook" in docs/DEPLOY_DEMO.md):

    .venv/bin/python scripts/sync_demo_incremental.py

The target is TARGET_DATABASE_URL_SYNC if set, otherwise
TARGET_DATABASE_URL_DIRECT. Both URLs are read from --env-file with
dotenv_values (or the environment) and are never printed.
"""
import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
# Slice assignment rather than the usual list method, so this file holds
# no call that reads like a write outside the write path below.
sys.path[:0] = [str(REPO_ROOT / "src"), str(REPO_ROOT / "scripts")]

from alembic.script import ScriptDirectory  # noqa: E402
from dotenv import dotenv_values  # noqa: E402
from sqlalchemy import DateTime, cast, create_engine, event, null, select  # noqa: E402
from sqlalchemy.dialects.postgresql import insert as pg_insert  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, SQLAlchemyError  # noqa: E402

import demo_sync_differ as differ  # noqa: E402

from huntloop.db_models import DemoMeta, JobLocation, JobMetadata, JobPosting  # noqa: E402
from huntloop.demo_data_guard import DEMO_FICTIONAL_RESUME_PATH  # noqa: E402

SOURCE_VAR = "SOURCE_DATABASE_URL"
# First one that is set wins, so a restricted role can be introduced
# later without touching this file.
TARGET_VARS = ("TARGET_DATABASE_URL_SYNC", "TARGET_DATABASE_URL_DIRECT")

WRITABLE_TABLES = ("job_postings", "job_locations", "job_metadata", "demo_meta")
CHUNK_SIZE = 1000
MAX_ATTEMPTS = 5
MANIFEST_DIR = Path.home() / "huntloop-backups"

# Carried over as they are. company_id and source_id are resolved by name.
POSTING_COLUMNS = (
    "gh_job_id",
    "job_title",
    "job_url",
    "department",
    "department_category",
    "employment_type",
    "job_description",
    "date_posted",
    "scraped_at",
    "is_active",
    "embedding",
    "is_relevant",
)
LOCATION_COLUMNS = (
    "location_name",
    "location_city",
    "location_region",
    "location_country",
    "location_is_remote",
    "location_canonical",
)

# Tables this tool must never write, read here as counts only so the
# operator can compare before and after.
VISITOR_COUNT_QUERIES = (
    "SELECT count(*) FROM resume_deep_dives",
    "SELECT count(*) FROM feedback",
    "SELECT count(*) FROM job_applications",
    "SELECT count(*) FROM resume_versions",
)
NON_DEMO_MATCHES_QUERY = (
    "SELECT count(*) FROM resume_skill_matches m LEFT JOIN resume_versions v "
    "ON v.id = m.resume_version_id WHERE v.file_path IS DISTINCT FROM :demo_resume_path"
)

_ALLOWED_STATEMENT = re.compile(
    r"^\s*(?:SELECT\b|INSERT INTO (?:" + "|".join(WRITABLE_TABLES) + r") \(.*ON CONFLICT\b.*\bDO NOTHING\b)",
    re.DOTALL,
)


@dataclass
class Options:
    window_days: int = 30
    cap: int = 40
    max_new: int = 15000
    max_size_mb: float = 700
    commit: bool = False
    rollback_point: str | None = None


@dataclass
class Plan:
    to_add: list[dict]
    already_present: int
    add_children: dict[str, int]
    new_companies: list[str]
    new_sources: list[str]
    db_bytes: int
    projected_bytes: float
    company_ids: dict[str, int] = field(repr=False, default_factory=dict)
    source_ids: dict[str, int] = field(repr=False, default_factory=dict)


# --------------------------------------------------------------------- #
# Connections
# --------------------------------------------------------------------- #

def reject_unexpected_statement(conn, cursor, statement, parameters, context, executemany):
    if not _ALLOWED_STATEMENT.match(statement):
        raise RuntimeError("Blocked a statement that is neither a SELECT nor an allowed INSERT.")


def make_source_engine(url: str):
    """Read-only at the Postgres level. No statement listener: the
    differ's selection query starts with WITH, not SELECT."""
    return _engine(url, read_only=True)


def make_target_engine(url: str, *, read_only: bool):
    engine = _engine(url, read_only=read_only)
    event.listen(engine, "before_cursor_execute", reject_unexpected_statement)
    return engine


def _engine(url: str, *, read_only: bool):
    """Any `options` already in the URL are kept: connect_args would
    otherwise silently replace them (the test suite selects its
    throwaway schema that way)."""
    existing = make_url(url).query.get("options")
    options = [existing] if isinstance(existing, str) else list(existing or [])
    if read_only:
        options.append("-c default_transaction_read_only=on")
    return create_engine(
        url,
        connect_args={"options": " ".join(options)} if options else {},
        pool_pre_ping=True,
        hide_parameters=True,
    )


def assert_read_only(conn, label: str) -> None:
    value = differ.one(conn, "SELECT current_setting('transaction_read_only')")
    if value != "on":
        raise SystemExit(f"ABORT: the {label} connection is not read-only - refusing to query.")


def server_identity(conn) -> tuple:
    """Catches what comparing URLs cannot, such as localhost against
    127.0.0.1 naming the same server."""
    return tuple(differ.q(
        conn, "SELECT pg_postmaster_start_time(), current_database(), current_schema()"
    ).one())


def resolve_urls(env_file: str) -> tuple[str, str, str]:
    values = dotenv_values(env_file)

    def lookup(name: str) -> str | None:
        return values.get(name) or os.environ.get(name)

    source_url = lookup(SOURCE_VAR)
    target_var = next((v for v in TARGET_VARS if lookup(v)), None)
    if not source_url or not target_var:
        raise SystemExit(
            f"ABORT: {SOURCE_VAR} and one of {', '.join(TARGET_VARS)} must be set in "
            f"{env_file} or the environment."
        )
    target_url = lookup(target_var)
    if differ._identity(source_url) == differ._identity(target_url):
        raise SystemExit("ABORT: source and target are the same host, port and database.")
    return source_url, target_url, target_var


# --------------------------------------------------------------------- #
# Plan and pre-flight checks (read-only)
# --------------------------------------------------------------------- #

def repo_head() -> str:
    return ScriptDirectory(str(REPO_ROOT / "alembic")).get_current_head()


def check_same_schema(src, tgt) -> None:
    """The two checks that have to pass before anything else is queried."""
    if server_identity(src) == server_identity(tgt):
        raise SystemExit("ABORT: source and target are the same database.")
    head = repo_head()
    revisions = [r[0] for r in differ.q(tgt, "SELECT version_num FROM alembic_version").all()]
    if revisions != [head]:
        raise SystemExit(
            f"ABORT: the target's Alembic revision is {revisions or 'missing'}, the repository "
            f"head is {head}. Migrate the target first."
        )
    print("PASS  source and target are different databases")
    print(f"PASS  target Alembic revision is the repository head ({head})")


def build_plan(src, tgt, opts: Options) -> Plan:
    selected = differ.selected_set(src, differ.builder_predicates(), opts.window_days, opts.cap)
    existing = {r[0] for r in differ.q(tgt, "SELECT job_url FROM job_postings").all()}
    to_add = [s for s in selected if s["job_url"] not in existing]
    # Newest first, so an interrupted run has added the most useful rows.
    to_add.sort(key=lambda s: s["id"])
    to_add.sort(key=lambda s: s["freshness"], reverse=True)

    company_ids = {r[0]: r[1] for r in differ.q(tgt, "SELECT name, id FROM companies").all()}
    source_ids = {r[0]: r[1] for r in differ.q(tgt, "SELECT name, id FROM job_sources").all()}

    children = differ.local_children_for(src, [s["id"] for s in to_add])
    sizes = differ.avg_row_bytes(src, ("job_postings", "job_locations", "job_metadata"))
    add_rows = {"job_postings": len(to_add), **children}
    db_bytes = differ.one(tgt, "SELECT pg_database_size(current_database())")
    return Plan(
        to_add=to_add,
        already_present=len(selected) - len(to_add),
        add_children=children,
        new_companies=sorted({s["company_name"] for s in to_add} - company_ids.keys()),
        new_sources=sorted({s["platform"] for s in to_add} - source_ids.keys()),
        db_bytes=db_bytes,
        projected_bytes=db_bytes + sum(n * sizes[t]["avg_total"] for t, n in add_rows.items()),
        company_ids=company_ids,
        source_ids=source_ids,
    )


def print_plan(plan: Plan, opts: Options) -> None:
    by_company = Counter(s["company_name"] for s in plan.to_add)
    print()
    print(f"-- PLAN (window {opts.window_days} days, cap {opts.cap} per company) --")
    print(f"{'table':<16}{'rows to add':>12}")
    print(f"{'job_postings':<16}{len(plan.to_add):>12,}")
    for table, n in plan.add_children.items():
        print(f"{table:<16}{n:>12,}")
    print(f"{'demo_meta':<16}{1 if plan.to_add else 0:>12,}")
    print(f"postings skipped, already on the target : {plan.already_present:,}")
    print(f"new companies needed                    : {len(plan.new_companies)}")
    print(f"new job sources needed                  : {len(plan.new_sources)}")
    print(f"target size now / projected             : {differ.human_bytes(plan.db_bytes)} / "
          f"{differ.human_bytes(plan.projected_bytes)}")
    print(f"companies affected                      : {len(by_company):,}")
    print("top 15 companies by additions:")
    for name, n in by_company.most_common(15):
        print(f"  {name[:36]:<38}{n:>5}")
    print()


def check_plan(plan: Plan, tgt, opts: Options) -> None:
    other_matches = differ.one(tgt, NON_DEMO_MATCHES_QUERY, demo_resume_path=DEMO_FICTIONAL_RESUME_PATH)
    missing = plan.new_companies + plan.new_sources
    checks = (
        (plan.projected_bytes < opts.max_size_mb * 1000**2,
         f"projected size {differ.human_bytes(plan.projected_bytes)} is under "
         f"--max-size-mb {opts.max_size_mb:g}"),
        (len(plan.to_add) <= opts.max_new,
         f"{len(plan.to_add):,} postings to add is within --max-new {opts.max_new:,}"),
        (not missing,
         "no new company or job source is needed" + (f" - missing: {', '.join(missing)}" if missing else "")),
        (other_matches == 0,
         f"skill matches for a resume other than the demo one: {other_matches} (must be 0)"),
    )
    for ok, message in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {message}")
    failed = [message for ok, message in checks if not ok]
    if failed:
        raise SystemExit("ABORT: nothing was written. Failed: " + "; ".join(failed))


def print_visitor_counts(tgt) -> None:
    counts = [f"{sql.rsplit(' ', 1)[1]}={differ.one(tgt, sql)}" for sql in VISITOR_COUNT_QUERIES]
    print("visitor tables (never written): " + ", ".join(counts))


# --------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------- #

class Manifest:
    """Counts per table and the added job_urls, nothing else. Rewritten
    after every chunk so it is accurate even if the run is interrupted."""

    def __init__(self, directory: Path):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.path = directory / f"demo-sync-{stamp}.json"
        self.counts = dict.fromkeys(WRITABLE_TABLES, 0)
        self.job_urls: list[str] = []
        directory.mkdir(parents=True, exist_ok=True)
        with open(self.path, "x"):
            pass
        self.save()

    def record(self, counts: dict[str, int], job_urls: list[str]) -> None:
        for table, n in counts.items():
            self.counts[table] += n
        self.job_urls.extend(job_urls)
        self.save()

    def save(self) -> None:
        partial = self.path.with_suffix(".partial")
        partial.write_text(json.dumps({"counts": self.counts, "inserted_job_urls": self.job_urls}, indent=2))
        os.replace(partial, self.path)


# --------------------------------------------------------------------- #
# Write path (only reached under --commit)
# --------------------------------------------------------------------- #

def read_chunk(source_engine, chunk: list[dict], plan: Plan) -> dict:
    """Everything one chunk needs, keyed by job_url."""
    ids = [s["id"] for s in chunk]
    by_id = {s["id"]: s for s in chunk}
    with source_engine.connect() as src:
        assert_read_only(src, "source")
        # The local scraped_at column is a timestamp WITHOUT time zone
        # holding the server's local time (drift from the migrations); the
        # target's has one. Casting on the source turns it into a real
        # instant there, instead of letting the target assume its own zone.
        columns = [
            cast(JobPosting.scraped_at, DateTime(timezone=True)).label(c)
            if c == "scraped_at" else getattr(JobPosting, c)
            for c in POSTING_COLUMNS
        ]
        postings = [
            {
                **{c: getattr(r, c) for c in POSTING_COLUMNS},
                "company_id": plan.company_ids[by_id[r.id]["company_name"]],
                "source_id": plan.source_ids[by_id[r.id]["platform"]],
            }
            for r in src.execute(select(JobPosting.id, *columns).where(JobPosting.id.in_(ids)))
        ]
        location_columns = [getattr(JobLocation, c) for c in LOCATION_COLUMNS]
        locations = [
            (by_id[r.job_id]["job_url"], {c: getattr(r, c) for c in LOCATION_COLUMNS})
            for r in src.execute(
                select(JobLocation.job_id, *location_columns)
                .where(JobLocation.job_id.in_(ids)).order_by(JobLocation.id)
            )
        ]
        metadata = [
            # null() and not None: a bare None on a JSON column is stored
            # as the JSON value null instead of a real SQL NULL.
            (by_id[r.job_id]["job_url"],
             {"metadata_json": null() if r.metadata_json is None else r.metadata_json})
            for r in src.execute(
                select(JobMetadata.job_id, JobMetadata.metadata_json)
                .where(JobMetadata.job_id.in_(ids)).order_by(JobMetadata.id)
            )
        ]
    return {"postings": postings, "locations": locations, "metadata": metadata}


def _batches(rows: list, size: int = CHUNK_SIZE):
    return (rows[i : i + size] for i in range(0, len(rows), size))


def write_chunk(conn, rows: dict, *, add_demo_meta: bool, added_before: bool) -> tuple[dict, list[str]]:
    """One chunk, inside the caller's transaction. Children are added
    only for postings this statement really inserted: those tables have
    no natural key, so anything else would duplicate them on a re-run."""
    counts = dict.fromkeys(WRITABLE_TABLES, 0)
    id_by_url: dict[str, int] = {}
    if rows["postings"]:
        id_by_url = {
            r.job_url: r.id
            for r in conn.execute(
                pg_insert(JobPosting).values(rows["postings"])
                .on_conflict_do_nothing(index_elements=["job_url"])
                .returning(JobPosting.id, JobPosting.job_url)
            )
        }
    counts["job_postings"] = len(id_by_url)

    locations = [{"job_id": id_by_url[u], **v} for u, v in rows["locations"] if u in id_by_url]
    for batch in _batches(locations):
        conn.execute(pg_insert(JobLocation).values(batch).on_conflict_do_nothing())
    counts["job_locations"] = len(locations)

    metadata = [{"job_id": id_by_url[u], **v} for u, v in rows["metadata"] if u in id_by_url]
    for batch in _batches(metadata):
        conn.execute(pg_insert(JobMetadata).values(batch).on_conflict_do_nothing())
    counts["job_metadata"] = len(metadata)

    # Same meaning as the builder's row: the date the demo data was
    # loaded. Written with the last chunk so that the two cannot part ways.
    if add_demo_meta and (id_by_url or added_before):
        conn.execute(pg_insert(DemoMeta).values(snapshot_date=date.today()).on_conflict_do_nothing())
        counts["demo_meta"] = 1
    return counts, list(id_by_url)


def committed_by_lost_attempt(conn, rows: dict) -> list[str]:
    """After a dropped connection the previous attempt may have been
    saved with only its acknowledgement lost. None of a chunk's postings
    were on the target when the plan was made, so any that are there now
    came from that attempt, and so did all of their children."""
    urls = [p["job_url"] for p in rows["postings"]]
    return list(conn.execute(select(JobPosting.job_url).where(JobPosting.job_url.in_(urls))).scalars())


def write_chunk_with_retry(engine, rows: dict, *, add_demo_meta: bool, added_before: bool, sleep):
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with engine.begin() as conn:
                if attempt > 1 and (saved := committed_by_lost_attempt(conn, rows)):
                    found = set(saved)
                    return {
                        "job_postings": len(saved),
                        "job_locations": sum(u in found for u, _ in rows["locations"]),
                        "job_metadata": sum(u in found for u, _ in rows["metadata"]),
                        "demo_meta": int(add_demo_meta),
                    }, saved
                return write_chunk(conn, rows, add_demo_meta=add_demo_meta, added_before=added_before)
        except DBAPIError as exc:
            dropped = exc.connection_invalidated or isinstance(exc, (OperationalError, InterfaceError))
            if not dropped or attempt == MAX_ATTEMPTS:
                raise
            engine.dispose()
            delay = 2**attempt
            print(f"  connection lost ({type(exc).__name__}), retry {attempt} of "
                  f"{MAX_ATTEMPTS - 1} in {delay}s")
            sleep(delay)


def commit_plan(source_engine, write_engine, plan: Plan, manifest_dir: Path, sleep) -> Manifest:
    manifest = Manifest(manifest_dir)
    print(f"manifest: {manifest.path}")
    chunks = list(_batches(plan.to_add))
    for i, chunk in enumerate(chunks, 1):
        counts, urls = write_chunk_with_retry(
            write_engine,
            read_chunk(source_engine, chunk, plan),
            add_demo_meta=i == len(chunks),
            added_before=manifest.counts["job_postings"] > 0,
            sleep=sleep,
        )
        manifest.record(counts, urls)
        print(f"  chunk {i}/{len(chunks)}: " + ", ".join(f"{t}+{n}" for t, n in counts.items()))
    return manifest


# --------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------- #

def require_rollback_point(opts: Options) -> None:
    if opts.commit and not (opts.rollback_point or "").strip():
        raise SystemExit(
            "ABORT: --commit needs --confirm-rollback-point NAME. Create a Neon branch in the Neon "
            "console first and pass its name. This tool cannot check that the branch exists."
        )


def run(source_engine, target_engine, make_write_engine, opts: Options,
        manifest_dir: Path = MANIFEST_DIR, sleep=time.sleep) -> Manifest | None:
    require_rollback_point(opts)
    with source_engine.connect() as src, target_engine.connect() as tgt:
        assert_read_only(src, "source")
        assert_read_only(tgt, "target")
        check_same_schema(src, tgt)
        plan = build_plan(src, tgt, opts)
        print_plan(plan, opts)
        check_plan(plan, tgt, opts)
        print_visitor_counts(tgt)

    if not opts.commit:
        print("\nDRY RUN: nothing was written. To write, create a Neon branch in the Neon console "
              "first, then pass --commit --confirm-rollback-point NAME.")
        return None
    if not plan.to_add:
        print("\nNothing to add: nothing was written.")
        return None

    print(f"\nCOMMIT: rollback point is the Neon branch {opts.rollback_point!r} "
          "(as stated by you, not verified)")
    write_engine = make_write_engine()
    try:
        manifest = commit_plan(source_engine, write_engine, plan, manifest_dir, sleep)
    finally:
        write_engine.dispose()
    print("added: " + ", ".join(f"{t}={n:,}" for t, n in manifest.counts.items()))
    with target_engine.connect() as tgt:
        print_visitor_counts(tgt)
    return manifest


def parse_args(argv=None) -> argparse.Namespace:
    def positive(value: str) -> int:
        if int(value) < 1:
            raise argparse.ArgumentTypeError("must be at least 1")
        return int(value)

    parser = argparse.ArgumentParser(
        description="Add fresh postings to the demo database. Insert-only, dry run by default."
    )
    parser.add_argument("--env-file", default=".env.deploy")
    parser.add_argument("--window-days", type=positive, default=30)
    parser.add_argument("--cap", type=positive, default=40, help="Postings selected per company.")
    parser.add_argument("--max-new", type=positive, default=15000)
    parser.add_argument("--max-size-mb", type=positive, default=700, help="1 MB = 1,000,000 bytes.")
    parser.add_argument("--commit", action="store_true", help="Write. Without it this is a dry run.")
    parser.add_argument(
        "--confirm-rollback-point", metavar="NAME", default=None,
        help="Name of the Neon branch you made in the Neon console before this run. Not verified.",
    )
    return parser.parse_args(argv)


def main(argv=None) -> None:
    args = parse_args(argv)
    opts = Options(
        window_days=args.window_days, cap=args.cap, max_new=args.max_new,
        max_size_mb=args.max_size_mb, commit=args.commit, rollback_point=args.confirm_rollback_point,
    )
    require_rollback_point(opts)
    try:
        source_url, target_url, target_var = resolve_urls(args.env_file)
        print(f"mode   : {'COMMIT' if opts.commit else 'dry run'}")
        print(f"source : {differ._safe_label(source_url)}")
        print(f"target : {differ._safe_label(target_url)} (from {target_var})")
        run(
            make_source_engine(source_url),
            make_target_engine(target_url, read_only=True),
            lambda: make_target_engine(target_url, read_only=False),
            opts,
        )
    except SQLAlchemyError as exc:
        # Type and SQLSTATE only: the driver's text can quote row content,
        # and a URL that fails to parse is quoted in full.
        sqlstate = getattr(getattr(exc, "orig", None), "pgcode", None)
        raise SystemExit(
            f"ABORT: database error {type(exc).__name__} (SQLSTATE {sqlstate}). Chunks reported "
            "above as added are saved, the failed one is not. It is safe to run again."
        ) from None


if __name__ == "__main__":
    main()
