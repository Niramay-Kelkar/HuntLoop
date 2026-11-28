"""
The refusal that stands between a destructive demo rebuild and real
visitors' data.

Why this module exists
----------------------
scripts/build_demo_dataset.py --force runs _force_clear_target(), which
issues DELETE FROM against 13 tables of the target database, and
scripts/deploy_demo_data.py ALWAYS invokes the builder with --force (so
that a rerun isn't a no-op). That combination was documented as the way
to "refresh the snapshot" - and it was safe for exactly as long as the
target held nothing but copied data.

It is not safe any more. The live Neon demo database now accumulates
rows that exist ONLY there, created by real visitors of the public demo:
Deep-Dives they ran (resume_deep_dives) and feedback they submitted
(feedback). Neither is reconstructible from the local database, because
the local database has never seen them. The force path deletes
resume_deep_dives outright, and resume_deep_dives additionally carries
ON DELETE CASCADE foreign keys to BOTH job_postings and resume_versions,
so clearing job_postings would take visitor Deep-Dives with it even if
that table were removed from the clear list.

So: before anything is deleted, count the rows that a rebuild would
destroy or that prove this target is a live public demo rather than a
development mirror, and refuse if there are any.

Design rules this module holds itself to
----------------------------------------
- Read only. Every statement here is a SELECT count(*). This module
  never writes, deletes or alters anything, on any database.
- Fail closed. A table that does not exist counts as zero rows (a
  freshly migrated target legitimately may not have every table). ANY
  other failure of the check itself - a permission error, a dropped
  connection, an unreadable column - is a refusal, never a pass. The
  guard would rather block a legitimate rebuild than wave through a
  destructive one it could not verify.
- Counts only, never content. Refusal messages name tables and print
  integers. No row, column value, resume text, feedback text, URL or
  credential is ever read into a message - the queries do not even
  select those columns.
- No change for a target that holds none of this. A local development
  mirror with no visitor data behaves exactly as it did before this
  module existed: the guard counts zeros and returns.
"""
import logging
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

# Postgres SQLSTATE for "relation does not exist". A missing table is the
# one failure that is NOT a refusal - see the module docstring.
_UNDEFINED_TABLE = "42P01"

# The long, deliberately unmistakable opt out. Anyone typing this has
# said, in words, what it does.
OVERRIDE_FLAG = "--i-understand-this-deletes-visitor-data"
OVERRIDE_DEST = "i_understand_this_deletes_visitor_data"

# The single resume row scripts/build_demo_dataset.py writes itself (an
# invented person, written from scratch for the demo). Defined here, and
# imported by the builder, so the guard's "a resume version the builder
# did not write is somebody's real resume" rule cannot drift away from
# the path the builder actually inserts.
DEMO_FICTIONAL_RESUME_PATH = "demo/jordan_alvarez_fictional_resume.txt"

# Every table scripts/build_demo_dataset.py's _force_clear_target()
# empties, in its foreign-key-safe order. The builder imports this rather
# than keeping its own copy, so this module's cascade analysis and the
# actual DELETE list are the same list.
CLEARED_TABLES = (
    # Before job_postings AND resume_versions: resume_deep_dives has a
    # NOT NULL foreign key to each of them.
    "resume_deep_dives",
    "job_locations",
    "job_metadata",
    "job_postings",
    "sponsor_fiscal_year_aggregates",
    "sponsor_overall_aggregates",
    "resume_ats_reports",
    "resume_versions",
    "job_applications",
    "demo_meta",
    "company_research",
    "companies",
    "job_sources",
)


@dataclass(frozen=True)
class OwnedTable:
    """A table whose rows can only have come into existence on the
    target itself, and so can never be rebuilt from the source."""

    table: str
    reason: str
    # Optional SQL WHERE clause narrowing the count to the rows that are
    # genuinely owned. Only used where the builder itself legitimately
    # writes rows into an otherwise owned table.
    predicate: str | None = None
    params: tuple[tuple[str, object], ...] = ()


# Presence of a row in ANY of these is a refusal.
#
# Two kinds are in here, for two different reasons, and the distinction
# is deliberate:
#   - rows the rebuild would actually destroy (resume_deep_dives,
#     job_applications, real resume_versions - directly deleted, and in
#     the first two cases also reachable by cascade);
#   - rows the rebuild would leave alone, but whose existence proves
#     this target is a live, publicly reachable demo with real visitors
#     on it (feedback). Blowing away every company id and every posting
#     under a visitor mid-session is not a thing to do unattended, even
#     though their feedback row itself survives.
BLOCKING_OWNED_TABLES = (
    OwnedTable(
        table="resume_deep_dives",
        reason=(
            "Deep-Dives run by visitors of the public demo. Cleared outright by the force "
            "path, and also cascade-deleted when job_postings or resume_versions is cleared. "
            "The builder never generates these - every row is somebody pressing the button."
        ),
    ),
    OwnedTable(
        table="feedback",
        reason=(
            "Feedback submitted by visitors through POST /feedback. Not deleted by the force "
            "path, but it exists only on the target and proves this is a live public demo, "
            "not a development mirror."
        ),
    ),
    OwnedTable(
        table="job_applications",
        reason=(
            "Application statuses set by a user. Cleared by the force path and cascade-deleted "
            "with job_postings. The builder always leaves this table empty."
        ),
    ),
    OwnedTable(
        table="resume_versions",
        reason=(
            "Real uploaded or ingested resumes. The force path deletes every row, including "
            "the extracted text. Counted here EXCLUDING the single fictional demo resume the "
            "builder writes itself, so a normal rebuild of a demo target is unaffected."
        ),
        predicate="file_path IS DISTINCT FROM :fictional_resume_path",
        params=(("fictional_resume_path", DEMO_FICTIONAL_RESUME_PATH),),
    ),
)

# Classified as live/target-only data, but deliberately NOT blocking.
#
# These are counters this project writes about its own spend and alerting
# state. The force path neither deletes them nor cascades into them, and
# they hold no visitor content - so refusing on them would mean every
# single rebuild of the live demo needs the override, which would turn
# the override into the normal path and the guard into noise. They are
# listed here so the classification is complete and reviewable, not
# because the guard acts on them.
NON_BLOCKING_LIVE_TABLES = (
    OwnedTable("tavily_usage", "Monthly Tavily credit ledger. Untouched by the force path."),
    OwnedTable("modal_usage", "Monthly Modal invocation ledger. Untouched by the force path."),
    OwnedTable("resend_usage", "Monthly Resend email ledger. Untouched by the force path."),
    OwnedTable("knock_usage", "Monthly Knock notification ledger. Untouched by the force path."),
    OwnedTable(
        "budget_alert_state",
        "Which budget-threshold alerts have already fired. Untouched by the force path.",
    ),
)

# Derived tables that a cleared table cascades into. Machine-generated
# and reproducible in principle, hold no visitor-authored content, and
# are empty on the demo target - so they do not block either. Listed so
# that a future reader can see they were considered rather than missed.
NON_BLOCKING_CASCADE_TABLES = (
    OwnedTable(
        "resume_skill_matches",
        "Machine-computed skill matches. Cascade-deleted with job_postings and "
        "resume_versions; derived data, never visitor-authored.",
    ),
    OwnedTable(
        "job_skills",
        "Machine-extracted skills. Cascade-deleted with job_postings; derived data, never "
        "copied to the demo target in the first place.",
    ),
)

# Every foreign-key chain that leads from a table the force path clears
# into another table, taken from huntloop.db_models and confirmed against
# the migrations. A cascade destroys rows even when the destination table
# is not in CLEARED_TABLES at all, which is the whole reason this map is
# written down.
#
# (chain of tables, the referential action at the final hop, owned?)
CASCADE_CHAINS = (
    (("job_postings", "resume_deep_dives"), "CASCADE", True),
    (("resume_versions", "resume_deep_dives"), "CASCADE", True),
    (("companies", "job_postings", "resume_deep_dives"), "CASCADE", True),
    (("job_postings", "job_applications"), "CASCADE", True),
    (("companies", "job_postings", "job_applications"), "CASCADE", True),
    (("job_postings", "resume_skill_matches"), "CASCADE", False),
    (("resume_versions", "resume_skill_matches"), "CASCADE", False),
    (("companies", "job_postings", "resume_skill_matches"), "CASCADE", False),
    (("job_postings", "job_locations"), "CASCADE", False),
    (("job_postings", "job_metadata"), "CASCADE", False),
    (("job_postings", "job_skills"), "CASCADE", False),
    (("companies", "job_postings"), "CASCADE", False),
    # Not a cascade: these two REFUSE the delete instead (no ondelete on
    # the foreign key). Both destinations are cleared earlier in
    # CLEARED_TABLES, which is what keeps the force path from erroring.
    (("companies", "company_research"), "NO ACTION", False),
    (("resume_versions", "resume_ats_reports"), "NO ACTION", False),
    # job_postings.source_id is SET NULL rather than CASCADE; job_postings
    # is cleared anyway, so nothing survives to be nulled.
    (("job_sources", "job_postings"), "SET NULL", False),
)


class OwnedDataCheckFailed(RuntimeError):
    """The read-only check could not be completed. Always a refusal."""


def _count_sql(owned: OwnedTable) -> str:
    sql = f"SELECT count(*) FROM {owned.table}"  # noqa: S608 - fixed names from this module
    if owned.predicate:
        sql = f"{sql} WHERE {owned.predicate}"
    return sql


def _is_missing_table(exc: BaseException) -> bool:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "pgcode", None) == _UNDEFINED_TABLE


def count_owned_rows(session, owned_tables=BLOCKING_OWNED_TABLES) -> dict[str, int]:
    """Read-only row counts for the owned tables, keyed by table name.

    A table that does not exist counts as 0. Any other failure raises
    OwnedDataCheckFailed - callers must treat that as a refusal, not as
    "probably fine".

    Each count runs inside its own SAVEPOINT, because a failed statement
    poisons the surrounding Postgres transaction and the remaining
    counts still have to be attempted.
    """
    counts: dict[str, int] = {}
    for owned in owned_tables:
        try:
            with session.begin_nested():
                counts[owned.table] = session.execute(
                    text(_count_sql(owned)), dict(owned.params)
                ).scalar_one()
        except SQLAlchemyError as exc:
            if _is_missing_table(exc):
                counts[owned.table] = 0
                continue
            raise OwnedDataCheckFailed(
                f"Could not count rows in {owned.table} on the target, so the rebuild cannot "
                f"be shown to be safe. Refusing to delete anything. "
                f"Underlying error type: {type(exc).__name__}."
            ) from exc
        except Exception as exc:  # noqa: BLE001 - fail closed on anything at all
            raise OwnedDataCheckFailed(
                f"Could not count rows in {owned.table} on the target, so the rebuild cannot "
                f"be shown to be safe. Refusing to delete anything. "
                f"Underlying error type: {type(exc).__name__}."
            ) from exc
    return counts


def _reason_for(table: str) -> str:
    for owned in BLOCKING_OWNED_TABLES:
        if owned.table == table:
            return owned.reason
    return ""


def refuse_if_target_has_owned_data(session, *, override: bool = False) -> dict[str, int]:
    """Guard the destructive rebuild. Call this BEFORE any DELETE.

    Counts the owned tables on the target read-only. With rows present
    and no override, raises SystemExit (a non-zero exit, nothing
    deleted). With rows present and override set, logs the counts that
    are about to be destroyed and returns them. With no rows, returns
    the zero counts and the caller proceeds exactly as before this
    guard existed.
    """
    try:
        counts = count_owned_rows(session)
    except OwnedDataCheckFailed as exc:
        raise SystemExit(str(exc)) from exc

    populated = {table: n for table, n in counts.items() if n > 0}

    if not populated:
        logger.info(
            "demo_data_guard: no visitor-owned rows found on the target "
            f"({', '.join(f'{t}={n}' for t, n in sorted(counts.items()))}) - rebuild may proceed."
        )
        return counts

    lines = [f"  {table}: {n} row(s) - {_reason_for(table)}" for table, n in sorted(populated.items())]

    if override:
        logger.warning(
            "demo_data_guard: %s was passed. The following visitor-owned rows on the target "
            "WILL BE DESTROYED and cannot be rebuilt from the source database:\n%s",
            OVERRIDE_FLAG,
            "\n".join(lines),
        )
        return counts

    raise SystemExit(
        "Refusing to clear the target: it holds visitor-owned data that this rebuild would "
        "destroy and that cannot be rebuilt from the source database.\n"
        + "\n".join(lines)
        + "\n\nA full rebuild deletes these rows and re-assigns every company id. Nothing has "
        "been deleted. An incremental sync that adds new postings without deleting anything is "
        "planned (see docs/DEPLOY_DEMO.md); until it exists, refresh the demo by hand only when "
        "you are willing to lose the rows above.\n"
        f"To proceed anyway and destroy them, pass {OVERRIDE_FLAG}."
    )
