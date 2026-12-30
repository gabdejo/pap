# src/pipelines/analytics/benchmark/removal.py
# ---------------------------------------------------------------------------
# Removing a benchmark whole, or one of its versions. The definitions
# writer is append-only by contract (it never updates or deletes a version:
# test_definitions guards it), so the operations that do delete live here,
# apart, and are asked for by name.
#
# delete_benchmark is the ONE implementation: the API
# (web/api/services/benchmarks.py) and the maintenance script
# scripts/delete_benchmark.py both call it. Its rules: a benchmark that
# another one holds as a constituent is refused, and an index entity that
# carries other series (ensure_benchmark adopts an existing one with the
# same procode) stays. The rows other pipelines
# hang on the benchmark's portfolio (the fund link, the tracking error
# measured against it, the contribution run's daily row...) are not named
# one by one: referencing_portfolio() asks the catalog which tables point
# at dim_portfolio, so a table added later does not block the removal.
#
# delete_version: takes one version out of the history, as if it had never
# been declared - the way to undo a version saved by mistake, which a
# correction on top cannot do when its date is wrong. The levels and the
# valuation carry no version in their key, so they go too and the caller
# rebuilds them from the versions that remain, in the same transaction.
# ---------------------------------------------------------------------------

from __future__ import annotations

import logging

from .definitions import PORTFOLIO_TYPE, benchmark, versions

logger = logging.getLogger(__name__)


class BenchmarkInUse(ValueError):
    """The benchmark's level series is a constituent (price or FX leg) of
    another benchmark: removing it would break that one's definition, and
    removing one of its versions would leave that one on levels computed
    from the series as it was."""


class LastVersion(ValueError):
    """The version is the only one the benchmark has: without it there is
    nothing to build the index from."""


# Removed in their own step, after what points at them.
_DEFINITION_TABLES = ("dim_benchmark_version",)

# Reported even at zero; the other tables only when they held something.
_ALWAYS_REPORTED = (
    "benchmark_assignment", "fact_tracking_error", "fact_contribution",
    "fact_positions_model", "fact_portfolio_valuation", "benchmark_constituent",
    "dim_benchmark_version", "fact_prices", "series_registry", "dim_portfolio",
    "dim_entity")


def referencing_portfolio(conn) -> list[tuple[str, str]]:
    """
    (table, column) of every foreign key onto dim_portfolio.portfolio_id,
    read from the catalog, without the definition tables. A table may come
    more than once (fact_tracking_error holds a portfolio as the fund and
    as the benchmark).
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT t.relname AS table_name, a.attname AS column_name
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
        WHERE c.contype = 'f'
          AND c.confrelid = 'dim_portfolio'::regclass
          AND array_length(c.conkey, 1) = 1
          AND n.nspname = current_schema()
        ORDER BY t.relname, a.attname
        """)
    return [(r["table_name"], r["column_name"]) for r in cur.fetchall()
            if r["table_name"] not in _DEFINITION_TABLES]


def holders(conn, series_id, portfolio_id: int) -> list[str]:
    """
    The names of the OTHER benchmarks that hold a level series as a
    constituent, on either side of a conversion too. Every version of the
    holder counts, not only the governing one: versions are append-only,
    so a basket that held the series still references it after a newer
    version dropped it. Reads only.
    """
    if series_id is None:
        return []
    cur = conn.cursor()
    cur.execute(
        """
        SELECT DISTINCT p.display_name, p.procode
        FROM benchmark_constituent c
        JOIN dim_benchmark_version v ON v.version_id = c.version_id
        JOIN dim_portfolio p ON p.portfolio_id = v.portfolio_id
        WHERE (c.series_id = %s OR c.fx_series_id = %s
               OR c.fx_divisor_series_id = %s)
          AND v.portfolio_id <> %s
        ORDER BY p.procode
        """,
        (series_id, series_id, series_id, portfolio_id))
    return [h["display_name"] or h["procode"] for h in cur.fetchall()]


def delete_benchmark(conn, portfolio_id: int) -> dict:
    """
    Removes a benchmark and everything that stands on it: every row that
    references its portfolio (the fund link, the materialized holdings and
    valuation, the tracking error and the contribution computed from it),
    the versions with their constituents, the level series with its
    prices, the portfolio and the index entity with its identifiers. The
    entity stays when other series hang off it.

    Raises LookupError for an unknown benchmark and BenchmarkInUse when
    another benchmark holds this one's level series: that one has to be
    removed first. Returns the rows removed per table. The caller owns the
    transaction: nothing is committed here, and rolling back undoes it all
    (which is how the script's --dry-run counts without deleting).
    """
    bench = benchmark(conn, portfolio_id)
    if bench is None or bench["portfolio_type"] != PORTFOLIO_TYPE:
        raise LookupError(f"No benchmark with portfolio_id {portfolio_id}.")
    pid, eid, sid = bench["portfolio_id"], bench["entity_id"], bench["series_id"]
    cur = conn.cursor()

    held_by = holders(conn, sid, pid)
    if held_by:
        raise BenchmarkInUse(
            f"{bench['display_name'] or bench['procode']} is a constituent of "
            f"{', '.join(held_by)}. Remove {'that benchmark' if len(held_by) == 1 else 'those benchmarks'} "
            "first: a new version of it would not release this one, because "
            "the versions already declared stay.")

    removed: dict[str, int] = {}

    # Everything keyed on the portfolio: all of it was computed from the
    # benchmark and means nothing without it - the fund link, the holdings
    # and valuation, the tracking error of a fund against it (the Risk
    # page), the row the contribution run writes for every portfolio with
    # a valuation. Before the versions: the holdings point at them too.
    for table, column in referencing_portfolio(conn):
        cur.execute(f'DELETE FROM "{table}" WHERE "{column}" = %s', (pid,))
        removed[table] = removed.get(table, 0) + cur.rowcount

    steps = [
        ("benchmark_constituent",
         "DELETE FROM benchmark_constituent WHERE version_id IN "
         "(SELECT version_id FROM dim_benchmark_version WHERE portfolio_id = %s)", pid),
        ("dim_benchmark_version", "DELETE FROM dim_benchmark_version WHERE portfolio_id = %s", pid),
        ("fact_prices", "DELETE FROM fact_prices WHERE series_id = %s", sid),
        ("series_registry", "DELETE FROM series_registry WHERE series_id = %s", sid),
        ("dim_portfolio", "DELETE FROM dim_portfolio WHERE portfolio_id = %s", pid),
    ]
    for table, sql, key in steps:
        if key is None:
            removed[table] = 0
            continue
        cur.execute(sql, (key,))
        removed[table] = cur.rowcount

    # The index entity is the benchmark's own unless ensure_benchmark
    # adopted an existing one. It goes, identifiers and all, only when it
    # is an index and no series is left on it; otherwise it stays whole.
    removed["dim_entity"] = 0
    if eid is not None:
        cur.execute(
            """
            SELECT e.entity_type,
                   (SELECT COUNT(*) FROM series_registry s WHERE s.entity_id = e.entity_id) AS series
            FROM dim_entity e WHERE e.entity_id = %s
            """, (eid,))
        entity = cur.fetchone()
        if entity and entity["entity_type"] == "index" and entity["series"] == 0:
            cur.execute("DELETE FROM dim_entity_identifiers WHERE entity_id = %s", (eid,))
            cur.execute("DELETE FROM dim_entity WHERE entity_id = %s", (eid,))
            removed["dim_entity"] = cur.rowcount
    removed = {table: n for table, n in removed.items() if n or table in _ALWAYS_REPORTED}
    return {"procode": bench["procode"], "display_name": bench["display_name"],
            "portfolio_id": pid, "removed": removed}


def removable_version(conn, portfolio_id: int, version_id: int) -> dict:
    """
    The version, when it can be removed. Raises LookupError for an unknown
    benchmark or a version that is not one of its own, LastVersion when it
    is the only one, and BenchmarkInUse when another benchmark holds this
    one's level series: the removal rebuilds these levels, and that one
    would keep the levels it computed from the old ones. Reads only.
    """
    bench = benchmark(conn, portfolio_id)
    if bench is None or bench["portfolio_type"] != PORTFOLIO_TYPE:
        raise LookupError(f"No benchmark with portfolio_id {portfolio_id}.")
    name = bench["display_name"] or bench["procode"]
    existing = versions(conn, portfolio_id)
    found = next((v for v in existing if v["version_id"] == version_id), None)
    if found is None:
        raise LookupError(f"Version {version_id} is not a version of {name}.")
    if len(existing) == 1:
        raise LastVersion(
            f"Version {version_id} is the only version of {name}: "
            "remove the benchmark instead.")
    held_by = holders(conn, bench["series_id"], portfolio_id)
    if held_by:
        raise BenchmarkInUse(
            f"{name} is a constituent of {', '.join(held_by)}: removing a version changes "
            f"its levels, and {'that benchmark' if len(held_by) == 1 else 'those benchmarks'} "
            "would keep the ones computed from the series as it was.")
    return found


def delete_version(conn, portfolio_id: int, version_id: int) -> dict:
    """
    Removes one version of a benchmark: its basket, the holdings
    materialized under it, and the mention of it in the versions that
    superseded it. The stored levels and valuation go as well - they were
    built with this version in the chain and have no version in their key -
    so the caller MUST rebuild (materialize) before committing; the
    versions that remain then govern, by the usual rule. The contribution
    run's daily row for the benchmark goes with the valuation it was
    computed from; that run writes it again for the days it covers.

    The tracking error measured against the benchmark goes from the first
    date this version's holdings were struck: those rows were computed
    with its weights, and the scheduled run only appends after the last
    stored date, so they would never be computed again and the history
    would mix two baskets. The earlier rows stay - the holdings behind
    them are another version's and do not change - and the scheduled run
    extends the history from there with the baskets that remain.

    Raises as removable_version() does. Returns the rows removed per table.
    The caller commits.
    """
    removable_version(conn, portfolio_id, version_id)
    bench = benchmark(conn, portfolio_id)
    cur = conn.cursor()
    cur.execute(
        "SELECT MIN(date) AS first FROM fact_positions_model "
        "WHERE portfolio_id = %s AND version_id = %s", (portfolio_id, version_id))
    struck = cur.fetchone()["first"]
    removed: dict[str, int] = {"fact_tracking_error": 0}
    if struck is not None:
        cur.execute(
            "DELETE FROM fact_tracking_error WHERE benchmark_portfolio_id = %s AND date >= %s",
            (portfolio_id, struck))
        removed["fact_tracking_error"] = cur.rowcount
    cur.execute(
        "UPDATE dim_benchmark_version SET supersedes_version_id = NULL "
        "WHERE supersedes_version_id = %s", (version_id,))
    steps = [
        ("fact_positions_model", "DELETE FROM fact_positions_model WHERE version_id = %s", version_id),
        ("benchmark_constituent", "DELETE FROM benchmark_constituent WHERE version_id = %s", version_id),
        ("dim_benchmark_version", "DELETE FROM dim_benchmark_version WHERE version_id = %s", version_id),
        ("fact_contribution",
         "DELETE FROM fact_contribution WHERE portfolio_id = %s", portfolio_id),
        ("fact_portfolio_valuation",
         "DELETE FROM fact_portfolio_valuation WHERE portfolio_id = %s", portfolio_id),
        ("fact_prices", "DELETE FROM fact_prices WHERE series_id = %s", bench["series_id"]),
    ]
    for table, sql, key in steps:
        if key is None:
            removed[table] = 0
            continue
        cur.execute(sql, (key,))
        removed[table] = cur.rowcount
    logger.info(
        f"benchmark {bench['procode']} (portfolio_id={portfolio_id}): version {version_id} "
        f"removed: {removed}")
    return {"procode": bench["procode"], "display_name": bench["display_name"],
            "version_id": version_id, "struck": struck, "removed": removed}
