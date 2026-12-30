# src/pipelines/analytics/benchmark/run.py
# ---------------------------------------------------------------
# Entry points for the benchmark analytics: define from a file,
# materialize one or every benchmark. Each run_* opens its own
# connection (get_connection owns commit/rollback); the modules it
# calls take the connection, so tests drive them inside a transaction
# they roll back.
#
# Definitions are append-only and come from humans (a JSON file, see
# definitions.define); materialization is derived data and can be
# re-run at any time - it regenerates the same facts from the same
# versions.
#
# stale_constituents() is the readiness question the scheduler job
# `benchmarks` asks before and after a run: which legs of the baskets
# in force today do not hold the date their source should have by now.
# A stale leg does not stop materialize() - its last price is carried
# forward - so this is what tells a complete level from an approximate
# one.
# ---------------------------------------------------------------

import json
import logging
from datetime import date
from pathlib import Path

from src.db.connection import get_connection
from src.pipelines.analytics.benchmark import definitions
from src.pipelines.analytics.benchmark.materialize import materialize

logger = logging.getLogger(__name__)


def run_define(spec_file, materialize_after: bool = True) -> dict:
    """
    Reads one definition file, appends the version it describes and,
    by default, materializes the benchmark in the same transaction -
    a definition that cannot be priced is rolled back with its facts.
    """
    spec = json.loads(Path(spec_file).read_text(encoding="utf-8"))
    with get_connection() as conn:
        result = definitions.define(conn, spec)
        if materialize_after and result.get("version_id") is not None:
            result["materialized"] = materialize(conn, result["portfolio_id"])
    return result


def run_materialize(procode: str | None = None, from_date=None) -> list[dict]:
    """
    Regenerates the facts of one benchmark (by procode) or of every
    active one. Each benchmark is its own transaction, so one that
    cannot be priced does not hold the others back; its error is
    logged and re-raised at the end. Without a procode, a benchmark
    that has no version yet is skipped with a warning (it was declared
    but never defined); with one, it is an error.
    """
    with get_connection() as conn:
        if procode:
            bench = definitions.benchmark_by_procode(conn, procode)
            if bench is None or bench["portfolio_type"] != definitions.PORTFOLIO_TYPE:
                raise ValueError(f"{procode} is not a benchmark portfolio.")
            targets = [bench]
        else:
            targets = []
            for bench in definitions.benchmarks(conn):
                if definitions.versions(conn, bench["portfolio_id"]):
                    targets.append(bench)
                else:
                    logger.warning(f"{bench['procode']}: no versions yet, skipped.")
    if not targets:
        logger.warning("No benchmark portfolios to materialize.")
        return []

    summaries, failures = [], []
    for bench in targets:
        try:
            with get_connection() as conn:
                summaries.append(materialize(conn, bench["portfolio_id"], from_date))
        except Exception as exc:
            logger.error(f"{bench['procode']}: materialization failed: {exc}")
            failures.append((bench["procode"], exc))
    if failures:
        names = ", ".join(p for p, _ in failures)
        raise RuntimeError(f"{len(failures)} benchmark(s) failed: {names}") from failures[0][1]
    return summaries


def run_changelog(procode: str) -> list[dict]:
    """The changelog rows of one benchmark (vw_benchmark_changelog)."""
    with get_connection() as conn:
        bench = definitions.benchmark_by_procode(conn, procode)
        if bench is None:
            raise ValueError(f"{procode} is not a benchmark portfolio.")
        return definitions.changelog(conn, bench["portfolio_id"])


# ---- Readiness of the constituents ---------------------------------

def expected_date(source: str, today: date) -> date:
    """The newest date a series of this source should hold on the morning
    of `today`. Each source publishes on its own calendar: Bloomberg
    closes with NYSE, LVA with Lima, the SBS files on reporting days
    (NYSE or Lima open), and the SBS publishes the valor cuota at t-2.
    A source not named here is held to the previous reporting day."""
    from src.calendars import calendar_nyse, calendar_xlim
    from src.calendars.calendar_sbs import prev_reporting_day

    if source == "bloomberg":
        return calendar_nyse.prev_business_day(today)
    if source == "lva":
        return calendar_xlim.prev_business_day(today)
    if source == "sbs_spp":
        return prev_reporting_day(prev_reporting_day(today))
    return prev_reporting_day(today)


def stale_legs(legs: list[dict], last_dates: dict, expected_of) -> list[dict]:
    """The legs whose series is behind. Pure. `legs` carry benchmark,
    label, series_id, source; `last_dates` is {series_id: date or None};
    `expected_of(source)` gives the date that source should hold. A
    series held by several benchmarks is reported once, under the first."""
    out, seen = [], set()
    for leg in legs:
        sid = leg["series_id"]
        if sid in seen:
            continue
        seen.add(sid)
        last, want = last_dates.get(sid), expected_of(leg["source"])
        if last is None or last < want:
            out.append({**leg, "last": last, "expected": want})
    return out


def constituent_legs(benchmark: str, constituents: list[dict]) -> list[dict]:
    """The series a basket is priced with, one leg each: the constituent's
    price and both sides of its conversion (the multiplier and the
    divisor). Pure. A stale divisor carries its last value forward just as
    a stale price does, so it holds the benchmark back the same way."""
    legs = []
    for c in constituents:
        legs.append({"benchmark": benchmark, "label": c["label"], "series_id": c["series_id"]})
        if c["fx_series_id"] is not None:
            legs.append({"benchmark": benchmark, "label": f"{c['label']} FX",
                         "series_id": c["fx_series_id"]})
        if c.get("fx_divisor_series_id") is not None:
            legs.append({"benchmark": benchmark, "label": f"{c['label']} FX divisor",
                         "series_id": c["fx_divisor_series_id"]})
    return legs


def stale_constituents(today: date | None = None) -> list[dict]:
    """
    Every price and conversion leg (multiplier and divisor) of the version
    in force today, over the active benchmarks, that does not hold its
    expected date. Empty when
    every benchmark can be materialized complete. A constituent that is
    itself a benchmark (source 'model') is skipped: its level is what
    materialization produces, in the same run.

    # ponytail: Bloomberg series are all held to the NYSE calendar. An
    # index of another market is reported stale on that market's
    # holidays; give those series their own calendar if it gets noisy.
    """
    today = today or date.today()
    legs = []
    with get_connection() as conn:
        for bench in definitions.benchmarks(conn):
            governing = [v for v in definitions.governing_versions(conn, bench["portfolio_id"])
                         if v["effective_from"] <= today]
            if not governing:
                continue
            legs += constituent_legs(
                bench["procode"], definitions.constituents(conn, governing[-1]["version_id"]))
        if not legs:
            return []
        cur = conn.cursor()
        cur.execute(
            """
            SELECT sr.series_id, sr.source, MAX(p.date) AS last
            FROM series_registry sr
            LEFT JOIN fact_prices p ON p.series_id = sr.series_id AND p.date <= %s
            WHERE sr.series_id = ANY(%s)
            GROUP BY sr.series_id, sr.source
            """,
            (today, sorted({leg["series_id"] for leg in legs})))
        held = {r["series_id"]: r for r in cur.fetchall()}

    for leg in legs:
        leg["source"] = held[leg["series_id"]]["source"]
    legs = [leg for leg in legs if leg["source"] != definitions.SOURCE_MODEL]
    return stale_legs(legs, {sid: r["last"] for sid, r in held.items()},
                      lambda source: expected_date(source, today))
