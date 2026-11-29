"""
Measures what a freshness-first refresh of the public demo's job_postings
table would do, without doing any of it.

This is a measurement tool, not a sync. It has no write path of any kind:
every statement it issues is a read, both connections are opened with
Postgres' own default_transaction_read_only=on, that setting is verified
before the first real query, and each connection runs inside a
transaction that is rolled back at the end. There is no flag that turns
any of this off. It refuses to run if the two URLs resolve to the same
host, port and database.

Why it exists
-------------
scripts/build_demo_dataset.py samples the demo snapshot by company
coverage: every company with at least one eligible posting, each capped
at PER_COMPANY_CAP postings, chosen with a US-location preference and
then by ascending posting id. Ascending id means *oldest first*, so a
snapshot taken today still shows whatever each company's first-scraped
postings were - which is why the live demo's newest posting is months
old. The alternative measured here keeps the same eligibility rule and
the same per-company cap but orders each company's postings by
freshness, newest first, and only considers postings inside a recency
window W.

Eligibility and the cap are not restated here. They are read out of
scripts/build_demo_dataset.py itself (PER_COMPANY_CAP, ATS_PLATFORMS,
and the predicate text of its own selection function, which this module
asserts still says what this module assumes), so the two cannot drift
apart silently.

What it reports
---------------
A matrix over windows W and caps C covering: the local candidate pool,
the selected set S(W,C), a freshness/liveness signal, a diff against the
demo database by job_url, protected rows on the demo that a removal
would destroy, per-table row and byte impact for an add-only and a
replace scenario, resulting database size against the free-plan cap,
per-company effects, and the demo's skills-matching state.

Running it
----------
Both URLs come from an env file, read with dotenv_values and passed only
into a connection - never onto a command line, never printed. Only the
host and database name of each connection is ever shown.

    .venv/bin/python scripts/demo_sync_differ.py \\
        --env-file .env.deploy \\
        --source-var SOURCE_DATABASE_URL \\
        --target-var TARGET_DATABASE_URL_DIRECT

Use the direct (non-pooled) demo connection: the pooled endpoint does not
reliably honour a session-level read-only transaction setting.
"""
import argparse
import inspect
import json
import logging
import os
import sys
from collections import defaultdict

SRC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
# Slice assignment rather than the usual list method, because
# tests/test_demo_sync_differ_read_only.py forbids every data-changing
# SQL keyword as a bare word anywhere in this file - including in prose.
# The guard stays blunt and unarguable; this is the small price.
sys.path[:0] = [SRC_DIR, SCRIPTS_DIR]

from dotenv import dotenv_values  # noqa: E402
from sqlalchemy import bindparam, create_engine, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

import build_demo_dataset as builder  # noqa: E402

from huntloop import demo_data_guard  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

# Windows (days) and caps the matrix covers. C of 25 and 60 are measured
# only for W=30, per the brief.
WINDOWS = (14, 30, 45, 60)
CAPS_BY_WINDOW = {14: (40,), 30: (25, 40, 60), 45: (40,), 60: (40,)}

FREE_PLAN_BYTES = 1024**3
ABORT_THRESHOLD_BYTES = 700 * 1000**2

# Tables with a foreign key into job_postings, taken from
# huntloop.db_models (verified against the migrations by
# huntloop.demo_data_guard.CASCADE_CHAINS, which this module reads).
FK_CHILDREN_OF_POSTINGS = (
    "job_locations",
    "job_metadata",
    "job_skills",
    "job_applications",
    "resume_skill_matches",
    "resume_deep_dives",
)
# Of those, the ones whose presence makes a posting untouchable: a row
# here exists only because a visitor acted, and the cascade would take
# it with the posting.
PROTECTING_CHILDREN = ("resume_deep_dives", "job_applications")


# --------------------------------------------------------------------- #
# Builder predicates, read from the builder
# --------------------------------------------------------------------- #

def builder_predicates() -> dict:
    """Pulls the cap and platform list straight off the builder module and
    asserts that its own selection function still expresses the
    eligibility rule this module reproduces in SQL. If the builder's rule
    ever changes, this raises instead of quietly measuring the wrong
    thing."""
    source = inspect.getsource(builder._select_sample_postings)
    expected_fragments = (
        "JobPosting.is_relevant.is_(True)",
        "JobPosting.embedding.isnot(None)",
        "JobSource.name == platform",
    )
    missing = [f for f in expected_fragments if f not in source]
    if missing:
        raise SystemExit(
            "scripts/build_demo_dataset.py's selection rule no longer contains "
            f"{missing} - this differ's SQL would measure a different eligibility "
            "rule than the builder applies. Reconcile the two before trusting any number."
        )
    return {
        "cap": builder.PER_COMPANY_CAP,
        "platforms": list(builder.ATS_PLATFORMS),
        "eligibility_sql": "jp.is_relevant IS TRUE AND jp.embedding IS NOT NULL",
    }


# --------------------------------------------------------------------- #
# Connections
# --------------------------------------------------------------------- #

def _identity(url: str) -> tuple:
    u = make_url(url)
    return (u.host, u.port, u.database)


def _safe_label(url: str) -> str:
    u = make_url(url)
    port = f":{u.port}" if u.port else ""
    return f"{u.host}{port}/{u.database}"


def _read_only_engine(url: str):
    """An engine every connection of which rejects a data change at the
    Postgres level, independently of this module never asking for one."""
    return create_engine(
        url,
        connect_args={"options": "-c default_transaction_read_only=on"},
        pool_pre_ping=True,
    )


def _assert_read_only(conn, label: str) -> None:
    value = conn.execute(text("SHOW default_transaction_read_only")).scalar_one()
    if str(value).lower() != "on":
        raise SystemExit(
            f"{label}: default_transaction_read_only is {value!r}, not 'on' - refusing to query."
        )
    print(f"  {label}: read-only confirmed (default_transaction_read_only={value})")


def q(conn, sql: str, **params):
    stmt = text(sql)
    expanding = [k for k, v in params.items() if isinstance(v, (list, tuple))]
    if expanding:
        stmt = stmt.bindparams(*[bindparam(k, expanding=True) for k in expanding])
    return conn.execute(stmt, params)


def one(conn, sql: str, **params):
    return q(conn, sql, **params).scalar_one()


# --------------------------------------------------------------------- #
# Local candidate pool and selection
# --------------------------------------------------------------------- #

def _eligible_cte(pred: dict) -> str:
    return f"""
    eligible AS (
        SELECT jp.id,
               jp.company_id,
               jp.source_id,
               jp.job_url,
               jp.date_posted,
               jp.scraped_at,
               COALESCE(jp.date_posted, jp.scraped_at) AS freshness
        FROM job_postings jp
        JOIN job_sources js ON js.id = jp.source_id
        WHERE js.name IN :platforms
          AND {pred['eligibility_sql']}
    )
    """


def local_pool(conn, pred: dict) -> dict:
    sql = f"""
    WITH {_eligible_cte(pred)}
    SELECT count(*) AS total,
           count(*) FILTER (WHERE date_posted IS NULL) AS null_date_posted,
           count(DISTINCT company_id) AS companies,
           max(freshness) AS newest
    FROM eligible
    """
    r = q(conn, sql, platforms=pred["platforms"]).one()
    return {"total": r.total, "null_date_posted": r.null_date_posted,
            "companies": r.companies, "newest": r.newest}


def local_window(conn, pred: dict, window: int, cap: int) -> dict:
    sql = f"""
    WITH {_eligible_cte(pred)},
    win AS (
        SELECT * FROM eligible
        WHERE freshness >= now() - make_interval(days => :window)
    ),
    per_company AS (
        SELECT company_id, source_id, count(*) AS n FROM win GROUP BY company_id, source_id
    )
    SELECT (SELECT count(*) FROM win) AS in_window,
           (SELECT count(*) FROM win WHERE date_posted IS NULL) AS null_date_posted,
           (SELECT count(DISTINCT company_id) FROM win) AS companies,
           (SELECT count(*) FROM per_company WHERE n > :cap) AS over_cap,
           (SELECT count(*) FROM win WHERE scraped_at >= now() - make_interval(days => 7)) AS seen_7d,
           (SELECT count(*) FROM win WHERE scraped_at >= now() - make_interval(days => 14)) AS seen_14d
    """
    r = q(conn, sql, platforms=pred["platforms"], window=window, cap=cap).one()
    return dict(r._mapping)


def selected_set(conn, pred: dict, window: int, cap: int) -> list[dict]:
    """S(W,C): eligible postings inside the window, newest first within
    each company/platform pair, capped at C. The per (company, platform)
    grouping mirrors the builder, which applies its cap once per platform
    per company."""
    sql = f"""
    WITH {_eligible_cte(pred)},
    win AS (
        SELECT * FROM eligible
        WHERE freshness >= now() - make_interval(days => :window)
    ),
    ranked AS (
        SELECT w.*, row_number() OVER (
                   PARTITION BY w.company_id, w.source_id
                   ORDER BY w.freshness DESC, w.id ASC
               ) AS rn
        FROM win w
    )
    SELECT r.id, r.company_id, r.source_id, r.job_url, r.freshness, r.scraped_at,
           c.name AS company_name, js.name AS platform
    FROM ranked r
    JOIN companies c ON c.id = r.company_id
    JOIN job_sources js ON js.id = r.source_id
    WHERE r.rn <= :cap
    """
    return [dict(row._mapping) for row in q(conn, sql, platforms=pred["platforms"],
                                            window=window, cap=cap)]


def scraped_at_age_buckets(conn, pred: dict, window: int) -> dict:
    sql = f"""
    WITH {_eligible_cte(pred)},
    win AS (
        SELECT * FROM eligible
        WHERE freshness >= now() - make_interval(days => :window)
    )
    SELECT count(*) FILTER (WHERE scraped_at >= now() - make_interval(days => 1))  AS d1,
           count(*) FILTER (WHERE scraped_at >= now() - make_interval(days => 3))  AS d3,
           count(*) FILTER (WHERE scraped_at >= now() - make_interval(days => 7))  AS d7,
           count(*) FILTER (WHERE scraped_at >= now() - make_interval(days => 14)) AS d14,
           count(*) FILTER (WHERE scraped_at >= now() - make_interval(days => 30)) AS d30,
           count(*) FILTER (WHERE scraped_at <  now() - make_interval(days => 30)) AS older,
           count(*) AS total
    FROM win
    """
    return dict(q(conn, sql, platforms=pred["platforms"], window=window).one()._mapping)


def scraped_at_refresh_signal(conn) -> dict:
    """Whether a scrape refreshes scraped_at for a posting still on the
    board. If it did, nearly every row in the table would carry a recent
    scraped_at; if it only ever marks first-seen, the recent slice is just
    the rows first seen recently."""
    sql = """
    SELECT count(*) AS total,
           count(*) FILTER (WHERE scraped_at >= now() - make_interval(days => 7)) AS seen_7d,
           count(*) FILTER (WHERE scraped_at >= now() - make_interval(days => 30)) AS seen_30d,
           count(*) FILTER (WHERE last_checked IS NOT NULL) AS with_last_checked,
           min(scraped_at) AS oldest,
           max(scraped_at) AS newest
    FROM job_postings
    """
    return dict(q(conn, sql).one()._mapping)


# --------------------------------------------------------------------- #
# Row size measurement (local)
# --------------------------------------------------------------------- #

def avg_row_bytes(conn, tables: tuple[str, ...]) -> dict[str, dict]:
    out = {}
    for t in tables:
        row = q(
            conn,
            """
            SELECT pg_total_relation_size(cast(:t AS regclass)) AS total_bytes,
                   pg_relation_size(cast(:t AS regclass)) AS heap_bytes
            """,
            t=t,
        ).one()
        n = one(conn, f"SELECT count(*) FROM {t}")  # noqa: S608 - fixed table list above
        out[t] = {
            "rows": n,
            "total_bytes": row.total_bytes,
            "heap_bytes": row.heap_bytes,
            "avg_total": (row.total_bytes / n) if n else 0.0,
            "avg_heap": (row.heap_bytes / n) if n else 0.0,
        }
    return out


# --------------------------------------------------------------------- #
# Demo-side reads
# --------------------------------------------------------------------- #

def demo_state(conn) -> dict:
    rows = q(conn, """
        SELECT jp.id, jp.job_url, jp.company_id, c.name AS company_name
        FROM job_postings jp JOIN companies c ON c.id = jp.company_id
    """).all()
    postings = {r.job_url: {"id": r.id, "company_name": r.company_name} for r in rows}

    protected_ids: dict[str, set[int]] = {}
    child_counts: dict[str, int] = {}
    for table in FK_CHILDREN_OF_POSTINGS:
        col = "job_id" if table in ("job_locations", "job_metadata", "job_skills") else "job_posting_id"
        try:
            ids = {r[0] for r in q(conn, f"SELECT DISTINCT {col} FROM {table}").all()}  # noqa: S608
            child_counts[table] = one(conn, f"SELECT count(*) FROM {table}")  # noqa: S608
        except Exception as exc:  # table absent on the demo schema
            print(f"  note: could not read {table} on the demo database ({type(exc).__name__})")
            ids, child_counts[table] = set(), 0
        protected_ids[table] = ids

    return {
        "postings": postings,
        "protected_ids": protected_ids,
        "child_counts": child_counts,
        "companies": {r[0]: r[1] for r in q(conn, "SELECT name, id FROM companies").all()},
        "sources": {r[0] for r in q(conn, "SELECT name FROM job_sources").all()},
        "company_research_company_ids": {
            r[0] for r in q(conn, "SELECT company_id FROM company_research").all()
        },
        "sponsor_overall": {
            r[0] for r in q(conn, "SELECT employer_name_normalized FROM sponsor_overall_aggregates").all()
        },
        "db_bytes": one(conn, "SELECT pg_database_size(current_database())"),
        "newest_posting": one(conn, "SELECT max(COALESCE(date_posted, scraped_at)) FROM job_postings"),
        "resume_skill_matches": one(conn, "SELECT count(*) FROM resume_skill_matches"),
        "feedback": one(conn, "SELECT count(*) FROM feedback"),
        "resume_versions": one(conn, "SELECT count(*) FROM resume_versions"),
        "matched_skills_present": one(
            conn, "SELECT count(*) FROM job_postings WHERE matched_skills IS NOT NULL"
        ),
        "missing_skills_present": one(
            conn, "SELECT count(*) FROM job_postings WHERE missing_skills IS NOT NULL"
        ),
    }


def demo_skill_name_sample(conn, limit: int = 12) -> list[tuple[str, int]]:
    """Top skill labels across the demo's legacy job_postings.matched_skills
    column, as short names and counts only. Used purely to answer whether
    those values could expose anything about a real resume - no posting or
    resume text is read."""
    try:
        rows = q(conn, """
            SELECT lower(trim(elem #>> '{}')) AS skill, count(*) AS n
            FROM job_postings jp,
                 LATERAL json_array_elements(jp.matched_skills) AS elem
            WHERE jp.matched_skills IS NOT NULL
              AND json_typeof(jp.matched_skills) = 'array'
            GROUP BY 1 ORDER BY n DESC LIMIT :limit
        """, limit=limit).all()
        return [(r.skill[:40], r.n) for r in rows]
    except Exception as exc:
        print(f"  note: skill-label aggregate unavailable ({type(exc).__name__})")
        return []


def local_children_for(conn, posting_ids: list[int]) -> dict[str, int]:
    out = {}
    for table, col in (("job_locations", "job_id"), ("job_metadata", "job_id")):
        if not posting_ids:
            out[table] = 0
            continue
        out[table] = one(
            conn, f"SELECT count(*) FROM {table} WHERE {col} IN :ids", ids=posting_ids  # noqa: S608
        )
    return out


def demo_children_for(conn, posting_ids: list[int]) -> dict[str, int]:
    out = {}
    for table in FK_CHILDREN_OF_POSTINGS:
        col = "job_id" if table in ("job_locations", "job_metadata", "job_skills") else "job_posting_id"
        if not posting_ids:
            out[table] = 0
            continue
        try:
            out[table] = one(
                conn, f"SELECT count(*) FROM {table} WHERE {col} IN :ids", ids=posting_ids  # noqa: S608
            )
        except Exception:
            out[table] = 0
    return out


# --------------------------------------------------------------------- #
# Diff + impact
# --------------------------------------------------------------------- #

def diff_for(selected: list[dict], demo: dict) -> dict:
    sel_by_url = {s["job_url"]: s for s in selected}
    demo_urls = set(demo["postings"].keys())
    to_add_urls = [u for u in sel_by_url if u not in demo_urls]
    already = [u for u in sel_by_url if u in demo_urls]
    aged_out_urls = [u for u in demo_urls if u not in sel_by_url]

    protected_union: set[int] = set()
    for t in PROTECTING_CHILDREN:
        protected_union |= demo["protected_ids"].get(t, set())

    aged_protected, aged_removable = [], []
    for u in aged_out_urls:
        (aged_protected if demo["postings"][u]["id"] in protected_union else aged_removable).append(u)

    per_table_protected = {
        t: sum(
            1 for u in aged_out_urls
            if demo["postings"][u]["id"] in demo["protected_ids"].get(t, set())
        )
        for t in FK_CHILDREN_OF_POSTINGS
    }

    return {
        "selected": len(selected),
        "to_add_urls": to_add_urls,
        "already": len(already),
        "aged_out_urls": aged_out_urls,
        "aged_protected_urls": aged_protected,
        "aged_removable_urls": aged_removable,
        "per_table_protected": per_table_protected,
        "sel_by_url": sel_by_url,
    }


def human_bytes(n: float) -> str:
    for unit, div in (("GB", 1000**3), ("MB", 1000**2), ("KB", 1000)):
        if abs(n) >= div:
            return f"{n / div:.1f} {unit}"
    return f"{n:.0f} B"


# --------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------- #

def main() -> None:
    parser = argparse.ArgumentParser(description="Dry-run differ for a freshness-first demo refresh.")
    parser.add_argument("--env-file", default=".env.deploy")
    parser.add_argument("--source-var", default="SOURCE_DATABASE_URL")
    parser.add_argument("--target-var", default="TARGET_DATABASE_URL_DIRECT")
    parser.add_argument("--json-out", default=None, help="Optional path for the raw numbers.")
    args = parser.parse_args()

    values = dotenv_values(args.env_file)
    source_url = values.get(args.source_var) or os.environ.get(args.source_var)
    target_url = values.get(args.target_var) or os.environ.get(args.target_var)
    if not source_url or not target_url:
        raise SystemExit(
            f"{args.source_var} and {args.target_var} must both be present in {args.env_file} "
            f"or the environment. Neither value is ever printed by this script."
        )
    if _identity(source_url) == _identity(target_url):
        raise SystemExit(
            "The source and the demo target resolve to the same host, port and database - "
            "refusing to run."
        )

    pred = builder_predicates()

    print("=" * 78)
    print("DEMO SYNC DIFFER - read-only measurement, no data is changed")
    print("=" * 78)
    print(f"source (local) : {_safe_label(source_url)}")
    print(f"target (demo)  : {_safe_label(target_url)}")
    print(f"builder rule   : cap={pred['cap']}  platforms={len(pred['platforms'])}  "
          f"eligibility={pred['eligibility_sql']}")
    print()

    src_engine = _read_only_engine(source_url)
    tgt_engine = _read_only_engine(target_url)

    report: dict = {}

    with src_engine.connect() as src, tgt_engine.connect() as tgt:
        _assert_read_only(src, "source (local)")
        _assert_read_only(tgt, "target (demo)")
        print()

        # ---------------- 1. local candidate pool ----------------
        pool = local_pool(src, pred)
        refresh = scraped_at_refresh_signal(src)
        print("-- 1. LOCAL CANDIDATES ------------------------------------------------------")
        print(f"eligible postings (all time)        : {pool['total']:,}")
        print(f"  with NULL date_posted (uses scraped_at): {pool['null_date_posted']:,}")
        print(f"  distinct companies                : {pool['companies']:,}")
        print(f"  newest freshness                  : {pool['newest']}")
        print(f"job_postings total (all rows)       : {refresh['total']:,}")
        print()

        sizes = avg_row_bytes(src, ("job_postings", "job_locations", "job_metadata",
                                    "companies", "company_research", "job_sources"))
        print("-- measured average row sizes (local, incl. indexes) -----------------------")
        for t, s in sizes.items():
            print(f"  {t:<18} rows={s['rows']:>9,}  avg/row={s['avg_total']:>9.0f} B "
                  f"(heap {s['avg_heap']:.0f} B)")
        print()

        # ---------------- 2. still-open signal ----------------
        print("-- 2. STILL-OPEN SIGNAL ----------------------------------------------------")
        print(f"rows whose scraped_at is within 7d  : {refresh['seen_7d']:,} of {refresh['total']:,}")
        print(f"rows whose scraped_at is within 30d : {refresh['seen_30d']:,} of {refresh['total']:,}")
        print(f"rows with a non-null last_checked   : {refresh['with_last_checked']:,}")
        print(f"scraped_at range                    : {refresh['oldest']} .. {refresh['newest']}")
        buckets = scraped_at_age_buckets(src, pred, 30)
        print(f"scraped_at age of eligible postings inside W=30 (n={buckets['total']:,}):")
        print(f"  <=1d {buckets['d1']:,}   <=3d {buckets['d3']:,}   <=7d {buckets['d7']:,}   "
              f"<=14d {buckets['d14']:,}   <=30d {buckets['d30']:,}   >30d {buckets['older']:,}")
        print()
        report["still_open"] = {"refresh": {k: str(v) for k, v in refresh.items()}, "buckets": buckets}

        # ---------------- demo state ----------------
        demo = demo_state(tgt)
        print("-- DEMO DATABASE NOW -------------------------------------------------------")
        print(f"job_postings      : {len(demo['postings']):,}")
        print(f"companies         : {len(demo['companies']):,}")
        print(f"newest posting    : {demo['newest_posting']}")
        print(f"database size     : {human_bytes(demo['db_bytes'])}")
        print(f"visitor-owned     : resume_deep_dives rows referencing "
              f"{len(demo['protected_ids']['resume_deep_dives'])} posting(s), "
              f"feedback={demo['feedback']}, resume_versions={demo['resume_versions']}")
        print(f"child rows        : " + ", ".join(
            f"{t}={demo['child_counts'][t]:,}" for t in FK_CHILDREN_OF_POSTINGS))
        print()

        # ---------------- matrix ----------------
        matrix_rows = []
        detail: dict[str, dict] = {}
        for window in WINDOWS:
            for cap in CAPS_BY_WINDOW[window]:
                key = f"W{window}_C{cap}"
                win = local_window(src, pred, window, cap)
                selected = selected_set(src, pred, window, cap)
                d = diff_for(selected, demo)

                add_ids = [d["sel_by_url"][u]["id"] for u in d["to_add_urls"]]
                add_children = local_children_for(src, add_ids)
                rm_ids = [demo["postings"][u]["id"] for u in d["aged_removable_urls"]]
                rm_children = demo_children_for(tgt, rm_ids)

                new_companies = sorted({
                    d["sel_by_url"][u]["company_name"] for u in d["to_add_urls"]
                } - set(demo["companies"].keys()))
                new_sources = sorted({
                    d["sel_by_url"][u]["platform"] for u in d["to_add_urls"]
                } - demo["sources"])

                add_bytes = (
                    len(d["to_add_urls"]) * sizes["job_postings"]["avg_total"]
                    + add_children["job_locations"] * sizes["job_locations"]["avg_total"]
                    + add_children["job_metadata"] * sizes["job_metadata"]["avg_total"]
                    + len(new_companies) * sizes["companies"]["avg_total"]
                )
                rm_bytes = (
                    len(rm_ids) * sizes["job_postings"]["avg_total"]
                    + rm_children["job_locations"] * sizes["job_locations"]["avg_total"]
                    + rm_children["job_metadata"] * sizes["job_metadata"]["avg_total"]
                )

                after_add = demo["db_bytes"] + add_bytes
                after_replace = demo["db_bytes"] + add_bytes - rm_bytes

                detail[key] = {
                    "window": window, "cap": cap, "win": win,
                    "selected": d["selected"], "to_add": len(d["to_add_urls"]),
                    "already": d["already"], "aged_out": len(d["aged_out_urls"]),
                    "aged_protected": len(d["aged_protected_urls"]),
                    "aged_removable": len(d["aged_removable_urls"]),
                    "per_table_protected": d["per_table_protected"],
                    "add_children": add_children, "rm_children": rm_children,
                    "new_companies": new_companies, "new_sources": new_sources,
                    "add_bytes": add_bytes, "rm_bytes": rm_bytes,
                    "after_add": after_add, "after_replace": after_replace,
                    "diff": d, "selected_rows": selected,
                }
                matrix_rows.append(key)

        print("-- 3./5. MATRIX ------------------------------------------------------------")
        hdr = (f"{'W/C':<9}{'elig_in_W':>10}{'S(W,C)':>9}{'add':>8}{'present':>9}"
               f"{'aged_out':>10}{'prot':>6}{'newco':>7}{'add_only':>11}{'replace':>11}")
        print(hdr)
        for key in matrix_rows:
            e = detail[key]
            print(f"{'W'+str(e['window'])+'/C'+str(e['cap']):<9}"
                  f"{e['win']['in_window']:>10,}{e['selected']:>9,}{e['to_add']:>8,}"
                  f"{e['already']:>9,}{e['aged_out']:>10,}{e['aged_protected']:>6}"
                  f"{len(e['new_companies']):>7}"
                  f"{human_bytes(e['after_add']):>11}{human_bytes(e['after_replace']):>11}")
        print()
        print("per-window candidate detail:")
        for key in matrix_rows:
            e = detail[key]
            w = e["win"]
            print(f"  {key}: companies_in_W={w['companies']:,} over_cap={w['over_cap']:,} "
                  f"null_date_posted_in_W={w['null_date_posted']:,} "
                  f"in_W_first_seen<=7d={w['seen_7d']:,} <=14d={w['seen_14d']:,}")
        print()

        # ---------------- per-table impact, recommended window ----------------
        rec_key = "W30_C40"
        e = detail[rec_key]
        sel_ids = [r["id"] for r in e["selected_rows"]]
        s_seen = one(
            src,
            "SELECT count(*) FROM job_postings WHERE id IN :ids "
            "AND scraped_at >= now() - make_interval(days => 7)",
            ids=sel_ids,
        ) if sel_ids else 0
        s_seen14 = one(
            src,
            "SELECT count(*) FROM job_postings WHERE id IN :ids "
            "AND scraped_at >= now() - make_interval(days => 14)",
            ids=sel_ids,
        ) if sel_ids else 0
        print(f"-- 2b. S({rec_key}) liveness: {s_seen:,} of {len(sel_ids):,} first seen <=7d, "
              f"{s_seen14:,} <=14d")
        print()

        print(f"-- 4. PER-TABLE IMPACT for {rec_key} --------------------------------------")
        print(f"{'table':<30}{'add-only +':>12}{'replace +':>12}{'replace -':>12}")
        rows_impact = [
            ("job_postings", e["to_add"], e["to_add"], len(e["diff"]["aged_removable_urls"])),
            ("job_locations", e["add_children"]["job_locations"],
             e["add_children"]["job_locations"], e["rm_children"]["job_locations"]),
            ("job_metadata", e["add_children"]["job_metadata"],
             e["add_children"]["job_metadata"], e["rm_children"]["job_metadata"]),
            ("companies", len(e["new_companies"]), len(e["new_companies"]), 0),
            ("job_sources", len(e["new_sources"]), len(e["new_sources"]), 0),
            ("demo_meta", 1, 1, 0),
            ("job_skills (cascade)", 0, 0, e["rm_children"]["job_skills"]),
            ("resume_skill_matches (cascade)", 0, 0, e["rm_children"]["resume_skill_matches"]),
            ("job_applications (cascade)", 0, 0, e["rm_children"]["job_applications"]),
            ("resume_deep_dives (PROTECTED)", 0, 0, 0),
        ]
        for name, a, ra, rr in rows_impact:
            print(f"{name:<30}{a:>12,}{ra:>12,}{rr:>12,}")
        print(f"approx bytes: add {human_bytes(e['add_bytes'])}, "
              f"reclaimed on replace {human_bytes(e['rm_bytes'])}")
        print()

        # company_research need for new companies
        if e["new_companies"]:
            have_research = one(
                src,
                "SELECT count(*) FROM company_research cr JOIN companies c ON c.id = cr.company_id "
                "WHERE c.name IN :names",
                names=e["new_companies"],
            )
        else:
            have_research = 0
        print(f"company_research: {len(e['new_companies'])} new company(ies); "
              f"{have_research} have a local snapshot, "
              f"{len(e['new_companies']) - have_research} have none locally")

        if e["new_companies"]:
            new_sponsors = {
                r[0] for r in q(
                    src,
                    "SELECT matched_sponsor_employer_name FROM companies "
                    "WHERE name IN :names AND matched_sponsor_employer_name IS NOT NULL",
                    names=e["new_companies"],
                ).all()
            }
        else:
            new_sponsors = set()
        print(f"sponsor aggregates: {len(new_sponsors - demo['sponsor_overall'])} employer(s) "
              f"would need a new overall-aggregate row")
        print()

        # ---------------- 6. per-company ----------------
        print(f"-- 6. PER-COMPANY EFFECTS for {rec_key} -----------------------------------")
        adds_by_company: dict[str, int] = defaultdict(int)
        for u in e["diff"]["to_add_urls"]:
            adds_by_company[e["diff"]["sel_by_url"][u]["company_name"]] += 1
        top = sorted(adds_by_company.items(), key=lambda kv: -kv[1])[:15]
        print("top 15 companies by additions:")
        for name, n in top:
            print(f"  {name[:36]:<38}{n:>5}")
        demo_by_company: dict[str, int] = defaultdict(int)
        for u, meta in demo["postings"].items():
            demo_by_company[meta["company_name"]] += 1
        kept_by_company: dict[str, int] = defaultdict(int)
        for u in e["diff"]["sel_by_url"]:
            if u in demo["postings"]:
                kept_by_company[demo["postings"][u]["company_name"]] += 1
        fully_aged = [c for c, n in demo_by_company.items() if kept_by_company.get(c, 0) == 0]
        print(f"companies whose demo postings all age out : {len(fully_aged):,} "
              f"of {len(demo_by_company):,}")
        print(f"brand-new companies                       : {len(e['new_companies']):,}")
        local_eligible_companies = pool["companies"]
        print(f"local companies with any eligible posting : {local_eligible_companies:,} "
              f"(demo has {len(demo['companies']):,})")
        print()

        # ---------------- 8. skills matching on the demo ----------------
        print("-- 8. SKILLS MATCHING ON THE DEMO ------------------------------------------")
        print(f"resume_skill_matches on demo      : {demo['resume_skill_matches']:,}")
        print(f"job_postings.matched_skills non-null: {demo['matched_skills_present']:,} "
              f"of {len(demo['postings']):,}")
        print(f"job_postings.missing_skills non-null: {demo['missing_skills_present']:,}")
        labels = demo_skill_name_sample(tgt)
        if labels:
            print("top legacy matched_skills labels on demo (name, count):")
            print("  " + ", ".join(f"{s} x{n}" for s, n in labels))
        print()

        report["detail"] = {
            k: {kk: vv for kk, vv in v.items() if kk not in ("diff", "selected_rows")}
            for k, v in detail.items()
        }
        report["demo"] = {
            "postings": len(demo["postings"]),
            "companies": len(demo["companies"]),
            "db_bytes": demo["db_bytes"],
            "newest_posting": str(demo["newest_posting"]),
            "resume_skill_matches": demo["resume_skill_matches"],
            "matched_skills_present": demo["matched_skills_present"],
            "child_counts": demo["child_counts"],
            "protected_posting_ids": {
                t: len(ids) for t, ids in demo["protected_ids"].items()
            },
        }
        report["local_pool"] = {k: str(v) for k, v in pool.items()}
        report["sizes"] = sizes
        report["cascade_chains"] = [
            {"chain": list(chain), "action": action, "owned": owned}
            for chain, action, owned in demo_data_guard.CASCADE_CHAINS
        ]
        report["free_plan_bytes"] = FREE_PLAN_BYTES
        report["abort_threshold_bytes"] = ABORT_THRESHOLD_BYTES

        src.rollback()
        tgt.rollback()

    print("-- SIZE AGAINST THE CAP ----------------------------------------------------")
    print(f"free-plan cap {human_bytes(FREE_PLAN_BYTES)}, proposed abort threshold "
          f"{human_bytes(ABORT_THRESHOLD_BYTES)}")
    print()
    print("No data was changed on either database. Both connections ran read-only "
          "and were rolled back.")

    if args.json_out:
        with open(args.json_out, "w") as fh:
            json.dump(report, fh, indent=2, default=str)
        print(f"raw numbers written to {args.json_out}")


if __name__ == "__main__":
    main()
