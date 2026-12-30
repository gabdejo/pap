# web/api/services/benchmarks.py
# ---------------------------------------------------------------------------
# Benchmarks service: what the tablero reads and writes about the
# composite indices, over src/pipelines/analytics/benchmark. The analytics
# module owns the rules (append-only versions, the chaining arithmetic,
# the three outputs); this module shapes its answers for the screen and
# resolves the catalog of series a basket can draw from.
# ---------------------------------------------------------------------------
from __future__ import annotations

import datetime as dt
import io
import logging

import numpy as np
import pandas as pd
import psycopg

from src.db import onboard
from src.db.connection import get_connection
from src.db.queries import get_entity_id
from src.pipelines.analytics.benchmark import definitions, removal
from src.pipelines.analytics.benchmark import materialize as materialize_module
from src.pipelines.analytics.benchmark.materialize import SOURCE_MODEL, materialize
from src.pipelines.prices.sbs.valor_cuota import afps
from web.api.services import spp
from web.api.services.spp import read as read_book, recent_cut

logger = logging.getLogger(__name__)


def _fund_of(procode) -> int | None:
    """The fund type behind an assigned entity's procode (SPP_X_F2 -> 2)."""
    parsed = afps.parse_procode(procode or "")
    return parsed[1] if parsed else None


def _summary(conn, bench: dict) -> dict:
    """One benchmark with its coverage: versions, stored levels, last level,
    and the house fund it is assigned to."""
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) AS n FROM dim_benchmark_version WHERE portfolio_id = %s",
                (bench["portfolio_id"],))
    versions = cur.fetchone()["n"]
    points, first, last, last_level = 0, None, None, None
    if bench["series_id"] is not None:
        cur.execute(
            "SELECT COUNT(*) AS n, MIN(date) AS first, MAX(date) AS last "
            "FROM fact_prices WHERE series_id = %s", (bench["series_id"],))
        row = cur.fetchone()
        points, first, last = row["n"], row["first"], row["last"]
        if last is not None:
            cur.execute("SELECT price FROM fact_prices WHERE series_id = %s AND date = %s",
                        (bench["series_id"], last))
            last_level = float(cur.fetchone()["price"])
    return {
        "portfolio_id": bench["portfolio_id"], "procode": bench["procode"],
        "display_name": bench["display_name"] or bench["procode"],
        "base_currency": bench["base_currency"], "status": bench["status"],
        "entity_id": bench["entity_id"], "series_id": bench["series_id"],
        "versions": int(versions), "points": int(points),
        "from": str(first) if first else None, "to": str(last) if last else None,
        "last_level": last_level,
        "fund": _fund_of(bench.get("assigned_procode")),
        "assigned_to": bench.get("assigned_procode"),
    }


def list_benchmarks() -> list[dict]:
    with get_connection() as conn:
        return [_summary(conn, b) for b in definitions.benchmarks(conn, status=None)]


def get(procode: str) -> dict | None:
    with get_connection() as conn:
        bench = definitions.benchmark_by_procode(conn, procode)
        if bench is None or bench["portfolio_type"] != definitions.PORTFOLIO_TYPE:
            return None
        return _summary(conn, bench)


def create(procode: str, display_name: str, base_currency: str = "PEN",
           fund: int | None = None) -> dict:
    """
    Creates a benchmark or renames it (the procode is the identity) and,
    when a fund type is given, assigns it to the house's fund of that
    type - the block of the return tables it will appear in.
    """
    with get_connection() as conn:
        bench = definitions.ensure_benchmark(conn, procode, display_name, base_currency)
        if fund is not None:
            if int(fund) not in afps.funds():
                raise ValueError(f"Unknown fund type {fund}.")
            target = afps.procode(afps.house_afp(), int(fund))
            entity_id = get_entity_id(conn, target, "fund")
            if entity_id is None:
                raise ValueError(
                    f"{target} is not registered yet: load the valor cuota book first.")
            definitions.assign(conn, bench["portfolio_id"], entity_id)
            bench = definitions.benchmark_by_procode(conn, bench["procode"])
        return _summary(conn, bench)


def delete(procode: str) -> dict:
    """
    Removes a benchmark with its versions, levels and fund link. One
    transaction: either everything goes or nothing does.
    """
    with get_connection() as conn:
        result = removal.delete_benchmark(conn, _portfolio_id(conn, procode))
    logger.info(f"benchmark {result['procode']} (portfolio_id={result['portfolio_id']}) "
                f"removed: {result['removed']}")
    return result


def check_version_removal(procode: str, version_id: int) -> dict:
    """The version, when it can be removed (reads only). LookupError for an
    unknown benchmark or version, ValueError when it is the only one or
    another benchmark holds this one's levels (removal.BenchmarkInUse)."""
    with get_connection() as conn:
        return removal.removable_version(conn, _portfolio_id(conn, procode), version_id)


def remove_version(procode: str, version_id: int) -> dict:
    """
    Removes one version and rebuilds the benchmark from the ones that
    remain, in ONE transaction (runs in the task): if the rebuild fails,
    the version and the stored series are back as they were.
    """
    with get_connection() as conn:
        pid = _portfolio_id(conn, procode)
        result = removal.delete_version(conn, pid, version_id)
        summary = materialize(conn, pid)
    summary["from"] = str(summary["from"])
    summary["to"] = str(summary["to"])
    summary["removed_version_id"] = version_id
    # The tracking error dates computed with the removed basket, gone with
    # it: the screen says so, since nothing recomputes them on its own
    # where the scheduled run is not on.
    summary["tracking_error_removed"] = result["removed"]["fact_tracking_error"]
    summary["tracking_error_from"] = str(result["struck"]) if result["struck"] else None
    return summary


def _portfolio_id(conn, procode: str) -> int:
    bench = definitions.benchmark_by_procode(conn, procode)
    if bench is None or bench["portfolio_type"] != definitions.PORTFOLIO_TYPE:
        raise LookupError(procode)
    return bench["portfolio_id"]


def versions(procode: str) -> list[dict]:
    """Every version with its basket, oldest first."""
    with get_connection() as conn:
        pid = _portfolio_id(conn, procode)
        return [_version_json(conn, v) for v in definitions.versions(conn, pid)]


def version_on(procode: str, day) -> dict | None:
    """The version whose basket prices the index on `day`, with its basket
    (definitions.version_on: by the holdings, not by the declared date).
    None when no version reaches the day."""
    with get_connection() as conn:
        v = definitions.version_on(conn, _portfolio_id(conn, procode), day)
        return _version_json(conn, v) if v else None


def _version_json(conn, v: dict) -> dict:
    basket = definitions.constituents(conn, v["version_id"])
    return {
        **{k: v[k] for k in ("version_id", "effective_from", "method",
                             "rebalance_frequency", "change_type", "reason",
                             "support_doc", "recorded_by", "supersedes_version_id")},
        "created_at": v["created_at"].isoformat(timespec="seconds"),
        "constituents": [{"series_id": c["series_id"], "label": c["label"],
                          "weight": float(c["weight"]),
                          "fx_series_id": c["fx_series_id"],
                          "fx_divisor_series_id": c["fx_divisor_series_id"],
                          "fx_procode": c["fx_procode"],
                          "fx_divisor_procode": c["fx_divisor_procode"],
                          "procode": c["procode"], "field": c["field"],
                          "source": c["source"]} for c in basket],
    }


def changelog(procode: str) -> list[dict]:
    with get_connection() as conn:
        pid = _portfolio_id(conn, procode)
        rows = definitions.changelog(conn, pid)
    return [{**r, "created_at": r["created_at"].isoformat(timespec="seconds"),
             "weight_before": None if r["weight_before"] is None else float(r["weight_before"]),
             "weight_after": None if r["weight_after"] is None else float(r["weight_after"]),
             "weight_delta": float(r["weight_delta"])} for r in rows]


def add_version(procode: str, payload: dict) -> int:
    """Appends one version. ValueError from the writer names the problem."""
    try:
        with get_connection() as conn:
            pid = _portfolio_id(conn, procode)
            return definitions.add_version(
                conn, pid,
                effective_from=payload["effective_from"],
                method=payload.get("method") or "buy_and_hold",
                change_type=payload["change_type"],
                reason=payload.get("reason"),
                constituents=payload.get("constituents") or [],
                rebalance_frequency=payload.get("rebalance_frequency"),
                support_doc=payload.get("support_doc"),
                recorded_by=payload.get("recorded_by"),
                supersedes_version_id=payload.get("supersedes_version_id"),
            )
    except psycopg.errors.CheckViolation as exc:
        # The frequencies the table accepts are a CHECK widened by a schema
        # file: a database bootstrapped before a frequency was added refuses
        # it, and the bare error says nothing the operator can act on.
        if "rebalance_frequency" not in (exc.diag.constraint_name or str(exc)):
            raise
        raise ValueError(
            f"This database does not accept the rebalancing frequency "
            f"'{payload.get('rebalance_frequency')}' yet: its schema is behind the code. "
            "Apply the schema files (scripts/bootstrap_db.py) and save again.") from None


def rebuild(procode: str) -> dict:
    """Materializes one benchmark in its own transaction (runs in the task)."""
    with get_connection() as conn:
        pid = _portfolio_id(conn, procode)
        summary = materialize(conn, pid)
    summary["from"] = str(summary["from"])
    summary["to"] = str(summary["to"])
    return summary


# ---- The series a basket can draw from -------------------------------------
# The pipeline spine (series_registry over fact_prices), whatever the
# source - Bloomberg, the SBS vector, the SPP valor cuota - minus the model
# series themselves: an index built from another index is a loop waiting to
# happen. A series is found by procode, name, ticker, Bloomberg parsekyable
# or ISIN, the way the operator knows it. The coverage (first, last, count)
# is read for the rows returned, not for the whole registry, so a search
# stays cheap on a large book.

_CATALOG_SQL = """
    SELECT sr.series_id, sr.field, sr.source, sr.status, sr.frequency,
           sr.default_start_date,
           e.entity_id, e.procode, e.entity_type, e.name,
           ds.ticker, ds.currency, ds.security_type,
           bbg.id_value AS parsekyable, isin.id_value AS isin
    FROM series_registry sr
    JOIN dim_entity e ON e.entity_id = sr.entity_id
    LEFT JOIN dim_security ds ON ds.entity_id = e.entity_id
    LEFT JOIN vw_entity_identifier_current bbg
        ON bbg.entity_id = e.entity_id AND bbg.id_type = 'parsekyable'
       AND bbg.source = 'bloomberg'
    LEFT JOIN LATERAL (
        SELECT i.id_value FROM vw_entity_identifier_current i
        WHERE i.entity_id = e.entity_id AND i.id_type = 'isin'
        ORDER BY i.source LIMIT 1
    ) isin ON TRUE
    WHERE sr.domain = 'prices' AND sr.source <> %(model)s
"""


def _catalog_rows(conn, q: str = "", limit: int = 50,
                  series_id: int | None = None) -> list[dict]:
    """The catalog query on an open connection (the tests use it directly)."""
    sql, params = _CATALOG_SQL, {"model": SOURCE_MODEL, "limit": int(limit)}
    if series_id is not None:
        sql += " AND sr.series_id = %(series_id)s"
        params["series_id"] = int(series_id)
    if q.strip():
        sql += """
      AND (e.procode ILIKE %(q)s OR COALESCE(e.name, '') ILIKE %(q)s
           OR COALESCE(ds.ticker, '') ILIKE %(q)s
           OR COALESCE(ds.security_name, '') ILIKE %(q)s
           OR COALESCE(bbg.id_value, '') ILIKE %(q)s
           OR COALESCE(isin.id_value, '') ILIKE %(q)s)"""
        params["q"] = f"%{q.strip()}%"
    sql += " ORDER BY e.procode, sr.field, sr.source LIMIT %(limit)s"
    cur = conn.cursor()
    cur.execute(sql, params)
    rows = cur.fetchall()

    coverage: dict[int, dict] = {}
    if rows:
        cur.execute(
            "SELECT series_id, COUNT(*) AS points, MIN(date) AS first, MAX(date) AS last "
            "FROM fact_prices WHERE series_id = ANY(%s) GROUP BY series_id",
            ([r["series_id"] for r in rows],))
        coverage = {c["series_id"]: c for c in cur.fetchall()}

    out = []
    for r in rows:
        cov = coverage.get(r["series_id"])
        ticker = r["parsekyable"] or r["ticker"]
        out.append({
            "series_id": r["series_id"], "entity_id": r["entity_id"],
            "procode": r["procode"], "entity_type": r["entity_type"], "name": r["name"],
            "field": r["field"], "source": r["source"], "status": r["status"],
            "frequency": r["frequency"],
            "default_start_date": (str(r["default_start_date"])
                                   if r["default_start_date"] else None),
            "ticker": ticker, "isin": r["isin"], "currency": r["currency"],
            "security_type": r["security_type"],
            "points": int(cov["points"]) if cov else 0,
            "from": str(cov["first"]) if cov else None,
            "to": str(cov["last"]) if cov else None,
            "label": r["procode"],
            "detail": " · ".join(x for x in (r["field"], r["source"], ticker or r["name"]) if x),
        })
    return out


def series_catalog(q: str = "", limit: int = 50) -> list[dict]:
    """Pickable series for the basket editor."""
    with get_connection() as conn:
        return _catalog_rows(conn, q, limit)


def register_series(payload: dict) -> dict:
    """
    Registers a Bloomberg ticker as a priced series (src.db.onboard does
    the writing) and answers with its catalog row plus `created`. The
    series has no prices yet: the Bloomberg machine fetches them on its
    next backfill run.
    """
    with get_connection() as conn:
        result = onboard.register_series(conn, payload)
        row = _catalog_rows(conn, limit=1, series_id=result["series_id"])[0]
    return {**row, "created": result["created"]}


def levels(procode: str, date_from=None, date_to=None) -> pd.DataFrame:
    """The stored level series as a DataFrame (date, level), ascending."""
    with get_connection() as conn:
        bench = definitions.benchmark_by_procode(conn, procode)
        if bench is None or bench["series_id"] is None:
            return pd.DataFrame(columns=["date", "level"])
        sql = "SELECT date, price AS level FROM fact_prices WHERE series_id = %s"
        params: list = [bench["series_id"]]
        if date_from:
            sql += " AND date >= %s::date"
            params.append(str(date_from))
        if date_to:
            sql += " AND date <= %s::date"
            params.append(str(date_to))
        cur = conn.cursor()
        cur.execute(sql + " ORDER BY date", params)
        rows = cur.fetchall()
    return pd.DataFrame([{"date": r["date"], "level": float(r["level"])} for r in rows],
                        columns=["date", "level"])


def export_xlsx(procode: str, date_from=None, date_to=None) -> bytes:
    """The level series as an in-memory Excel, most recent first."""
    df = levels(procode, date_from, date_to)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.sort_values("date", ascending=False).to_excel(
            writer, sheet_name=procode[:31], index=False)
    return buf.getvalue()


def levels_points(procode: str, date_from=None, date_to=None) -> dict | None:
    """The level series as [date, level] points, for the chart; None when
    the benchmark does not exist."""
    with get_connection() as conn:
        bench = definitions.benchmark_by_procode(conn, procode)
    if bench is None or bench["portfolio_type"] != definitions.PORTFOLIO_TYPE:
        return None
    df = levels(procode, date_from, date_to)
    return {"procode": procode, "display_name": bench["display_name"] or procode,
            "points": [[str(d), float(v)] for d, v in zip(df["date"], df["level"])]}


def benchmark_table(procode: str, limit: int | None) -> dict | None:
    """
    One benchmark's levels over the SAME date grid as the valor cuota book.

    The question this table answers is "which days is the index
    missing", so the rows are the days WITH valor cuota - not the days
    the index has. Listing only the latter would make a day without a
    level simply disappear, which is exactly what one needs to see.
    Returns None for an unknown benchmark.
    """
    with get_connection() as conn:
        bench = definitions.benchmark_by_procode(conn, procode)
        if bench is None or bench["series_id"] is None:
            return None
        date_from = recent_cut(["valor_cuota"], limit) if limit else None
        book = read_book(["valor_cuota"], date_from=date_from)
        if book.empty:
            return {"procode": procode, "display_name": bench["display_name"] or procode,
                    "columns": [], "rows": [], "missing": 0, "dates": 0}
        grid = list(book["date"])
        # The days the house fund already has from FMS count as days with
        # valor cuota: the index is expected on them too.
        house = _house_series(bench)
        if house:
            grid += [d for d in sorted(_fms_tail(conn, house["series_id"])) if d > grid[-1]]
        if limit is not None:
            grid = grid[-int(limit):]
        cur = conn.cursor()
        cur.execute(
            "SELECT date, price FROM fact_prices WHERE series_id = %s "
            "AND date BETWEEN %s AND %s",
            (bench["series_id"], grid[0], grid[-1]))
        stored = {r["date"]: float(r["price"]) for r in cur.fetchall()}

    rows, missing = [], 0
    for day in reversed(grid):
        level = stored.get(day)
        if level is None:
            missing += 1
        rows.append({"date": str(day), "values": [level]})
    return {"procode": procode, "display_name": bench["display_name"] or procode,
            "columns": [{"col": procode, "label": bench["display_name"] or procode}],
            "rows": rows, "missing": missing, "dates": len(rows)}


# ---- The Panel: return windows and risk -------------------------------------
# The same windows the SPP tablero shows, for one index: its own returns,
# the house fund it is assigned to, and the fund's excess over it. An
# assigned index is read on the valor cuota closing grid (forward-filled,
# as in the SPP tables); an unassigned one on its own dates.
#
# Two things differ from the SPP tables, both on the newest day only:
#   - THE FUND RUNS AHEAD OF THE SBS BOOK. The SBS publishes the valor
#     cuota at t-2; FMS has the house's own at t-1 (the holdings feed
#     writes it to fact_portfolio_valuation). The house fund is therefore
#     the SBS series plus the FMS dates after its last one (_fms_tail).
#     The SBS stays the record: once it publishes a date, that date is
#     read from it and the FMS figure is no longer used. The SPP module
#     does not do this - it compares against peers that only exist at t-2.
#   - THE CONTROL DATE IS THE LAST DAY BOTH SIDES HAVE. Reading the index
#     at-or-before a day it has not reached would print a flat index and
#     the fund's whole return as excess; the table stops at the index's
#     last level instead (_control).

MIN_RISK_OBSERVATIONS = 20
# The windows that carry a tracking error, each with the reference dates
# it runs between (base close, end close): every column that spans more
# than one day. The single-day columns have one return and no dispersion.
# The short ones (5D, the months) are a handful of returns annualized -
# noisy by construction, shown because the desk asked for the figure.
RISK_WINDOWS = {
    "d5": ("t5", "t"), "mtd": ("month", "t"),
    "m1": ("month1", "month"), "m2": ("month2", "month1"),
    "m3": ("m3", "t"), "m6": ("m6", "t"), "ytd": ("year", "t"), "fy": ("fy", "t"),
    "m12": ("m12", "t"), "a1": ("year1", "year"),
    "a3": ("a3", "t"), "a5": ("a5", "t"), "a10": ("a10", "t"),
}
RISK_WINDOW_KEYS = tuple(RISK_WINDOWS)
# A standard deviation needs two returns; the table asks for no more.
MIN_WINDOW_OBSERVATIONS = 2
# How far before the oldest base the series are read, to tell a series
# that already quoted by that base from one that starts inside the window.
COVERAGE_LOOKBACK_DAYS = 15


def _own_dates(conn, series_id: int) -> list:
    cur = conn.cursor()
    cur.execute("SELECT date FROM fact_prices WHERE series_id = %s ORDER BY date", (series_id,))
    return [r["date"] for r in cur.fetchall()]


# Relative gap under which the FMS and the SBS valor cuota of a day are
# the same number (they differ in stored precision only).
TAIL_TOLERANCE = 1e-6

# The FMS portfolio of a house fund is the own account whose
# dim_portfolio.parent_entity_id is the fund's entity (the one that carries
# the SBS series; 22_dim_portfolio.sql). `seam` is that portfolio's valor
# cuota on the last SBS date, read to check the two sources agree there.
_FMS_TAIL_SQL = """
    WITH last AS (
        SELECT date, price FROM fact_prices
        WHERE series_id = %(series_id)s ORDER BY date DESC LIMIT 1
    )
    SELECT p.procode, v.date, v.valor_cuota,
           last.date AS seam_date, last.price AS sbs, a.valor_cuota AS seam
    FROM series_registry sr
    CROSS JOIN last
    JOIN dim_portfolio p
      ON p.parent_entity_id = sr.entity_id AND p.portfolio_type = 'own_account'
    JOIN fact_portfolio_valuation v
      ON v.portfolio_id = p.portfolio_id AND v.source = p.source AND v.date > last.date
    LEFT JOIN fact_portfolio_valuation a
      ON a.portfolio_id = p.portfolio_id AND a.source = p.source AND a.date = last.date
    WHERE sr.series_id = %(series_id)s
    ORDER BY v.date, p.portfolio_id
"""


def _fms_tail(conn, series_id: int) -> dict:
    """
    {date: valor cuota} the house fund has in FMS AFTER the last date of
    its SBS series `series_id`. Empty when the SBS is up to date or no
    own account is linked to the fund's entity.

    The seam is checked: on the last SBS date the linked portfolio must
    hold the same figure (TAIL_TOLERANCE). If it does not, or has no row
    that day, the tail is dropped with a warning - a wrong link or a
    restated close would otherwise show up as a jump in the daily return.
    """
    cur = conn.cursor()
    cur.execute(_FMS_TAIL_SQL, {"series_id": series_id})
    rows = cur.fetchall()
    for r in rows:
        if r["seam"] is None or abs(float(r["seam"]) - r["sbs"]) > TAIL_TOLERANCE * r["sbs"]:
            logger.warning(
                f"{r['procode']}: FMS valor cuota on {r['seam_date']} is {r['seam']}, "
                f"the SBS has {r['sbs']}; FMS dates after it are not used.")
            return {}
    return {r["date"]: float(r["valor_cuota"]) for r in rows}


def _house_series(bench: dict) -> dict | None:
    """The SBS valor cuota series of the house fund a benchmark is
    assigned to (spp._registry's row), or None when it is unassigned."""
    fund = _fund_of(bench.get("assigned_procode"))
    if fund is None:
        return None
    reg = spp._registry(["valor_cuota"], funds=[fund], names=[spp.house()])
    return reg[0] if reg else None


def _fund_levels(prices: pd.DataFrame, tail: dict, date_from=None, date_to=None) -> pd.Series:
    """The house fund's level series by date: the SBS prices (spp._prices'
    frame, already bounded) plus the FMS tail inside the same bounds."""
    lo = pd.to_datetime(date_from).date() if date_from else None
    hi = pd.to_datetime(date_to).date() if date_to else None
    levels = dict(zip(prices["date"], prices["price"].astype(float)))
    levels.update({d: v for d, v in tail.items()
                   if (lo is None or d >= lo) and (hi is None or d <= hi)})
    return pd.Series(levels, dtype=float).sort_index()


def _control(conn, series_id: int, dates: list, day=None):
    """The control date: the last of `dates` (the fund's grid) on or
    before `day` that the index has reached; the latest such date when
    no day is given. With an index that has no level at all it is the
    last fund date on or before `day`, so the fund's own row still
    prints. None when nothing precedes `day`."""
    asked = spp._control_date(dates, day)
    if asked is None:
        return None
    cur = conn.cursor()
    cur.execute("SELECT MAX(date) AS last FROM fact_prices WHERE series_id = %s", (series_id,))
    last = cur.fetchone()["last"]
    return (spp._control_date(dates, min(asked, last)) if last else None) or asked


def windows(procode: str, day=None) -> dict | None:
    """Return windows of one benchmark at a control date (the last close
    on or before `day` that the index has reached; the latest one when
    none is given). None when the benchmark does not exist."""
    with get_connection() as conn:
        bench = definitions.benchmark_by_procode(conn, procode)
        if bench is None or bench["portfolio_type"] != definitions.PORTFOLIO_TYPE:
            return None
        name = bench["display_name"] or procode
        empty = {"procode": procode, "control": None, "dates": {}, "columns": [], "rows": []}
        if bench["series_id"] is None:
            return empty
        fund = _fund_of(bench.get("assigned_procode"))
        reg = spp._registry(["valor_cuota"]) if fund is not None else []
        house_name = spp.house() if fund is not None else None
        house_series = next((s for s in reg
                             if s["fund"] == fund and s["afp"] == house_name), None)
        dates = spp._grid(reg) if house_series else []
        tail: dict = {}
        if dates:
            tail = _fms_tail(conn, house_series["series_id"])
            dates = dates + [d for d in sorted(tail) if d > dates[-1]]
        else:
            house_series = None
            dates = _own_dates(conn, bench["series_id"])
        if not dates:
            return empty
        control = _control(conn, bench["series_id"], dates, day)
        if control is None:
            return empty
        ref = spp.reference_dates(dates, control)
        stored = spp._levels_at_or_before(conn, [bench["series_id"]], ref.values())
        lv = stored.get(bench["series_id"], {})

    keys = [k for k, _, u in spp.RETURN_KEYS if u != "level"]
    own = spp._window_returns({k: (lv.get(d) if d is not None else None) for k, d in ref.items()})
    rows = [{"label": name, "kind": "benchmark", "values": {k: own.get(k) for k in keys}}]
    if house_series:
        at = {**spp._at([house_series], ref.values())[house_series["col"]], **tail}
        fund_r = spp._window_returns({k: (at.get(d) if d is not None else None)
                                      for k, d in ref.items()})
        label = f"{house_name} F{fund}"
        rows.insert(0, {"label": label, "kind": "fund",
                        "values": {k: fund_r.get(k) for k in keys}})
        rows.append({"label": "Excess", "kind": "excess",
                     "values": spp._excess(fund_r, own, keys)})
        rows += _risk_rows(procode, [house_series], ref, keys, tail)
    return {"procode": procode, "control": str(ref["t"]),
            "dates": {k: (str(x) if x else None) for k, x in ref.items()},
            "columns": spp.return_columns(ref, with_level=False), "rows": rows}


def _risk_rows(procode: str, fund_series: list[dict], ref: dict, keys: list,
               tail: dict | None = None) -> list[dict]:
    """
    The tracking error and information ratio rows of the windows table:
    the fund against the index over each window of RISK_WINDOWS, between
    the window's base close and its end close, annualized. Both series
    are read once, from the oldest base on.

    A window gets a figure only when BOTH series already quoted by its
    base close: an index born in March has no 12M or 3Y tracking error,
    rather than the figure of the months it does have under that heading.
    """
    spans = {k: (ref.get(a), ref.get(b)) for k, (a, b) in RISK_WINDOWS.items()}
    spans = {k: s for k, s in spans.items() if s[0] is not None and s[1] is not None}
    te = {k: None for k in keys}
    ir = {k: None for k in keys}
    if spans:
        first = min(s[0] for s in spans.values()) - dt.timedelta(days=COVERAGE_LOOKBACK_DAYS)
        last = ref["t"]
        df = levels(procode, first, last)
        own = pd.Series(df["level"].to_numpy(dtype=float), index=list(df["date"]))
        fund = _fund_levels(spp._prices(fund_series, first, last), tail or {}, first, last)
        for k, (base, end) in spans.items():
            if not ((own.index <= base).any() and (fund.index <= base).any()):
                continue
            m = risk_metrics(own[(own.index >= base) & (own.index <= end)],
                             fund[(fund.index >= base) & (fund.index <= end)],
                             min_observations=MIN_WINDOW_OBSERVATIONS)
            te[k], ir[k] = m["tracking_error"], m["information_ratio"]
    return [{"label": "Tracking error", "kind": "te", "unit": "pct", "values": te},
            {"label": "Information ratio", "kind": "ir", "unit": "ratio", "values": ir}]


def risk_metrics(bench: pd.Series, fund: pd.Series | None = None,
                 min_observations: int = MIN_RISK_OBSERVATIONS) -> dict:
    """
    Realized risk from two level series indexed by date. Volatility is the
    annualized standard deviation of daily log returns; the tracking error
    that of the fund's return minus the index's, on the dates BOTH quote;
    the information ratio the annualized mean of that difference over the
    tracking error. The year is counted in the observations the window
    actually has (returns per calendar year), not an assumed 252. Any
    figure with fewer than `min_observations` returns is None.
    """
    out = {"volatility": None, "fund_volatility": None, "tracking_error": None,
           "information_ratio": None, "active_return": None, "observations": 0,
           "from": None, "to": None}

    def returns(levels: pd.Series) -> tuple[pd.Series, float]:
        levels = levels.dropna().sort_index()
        levels = levels[levels > 0]
        if len(levels) < 2:
            return pd.Series(dtype=float), 0.0
        r = np.log(levels).diff().iloc[1:]
        days = (pd.Timestamp(levels.index[-1]) - pd.Timestamp(levels.index[0])).days
        return r, (len(r) / (days / 365.25) if days > 0 else 0.0)

    r_b, per_year = returns(bench)
    if len(r_b) >= min_observations:
        out["volatility"] = float(r_b.std(ddof=1) * np.sqrt(per_year))
    if fund is None:
        out["observations"] = int(len(r_b))
        if len(r_b):
            out["from"], out["to"] = str(bench.dropna().index.min()), str(bench.dropna().index.max())
        return out

    both = pd.concat([bench.rename("b"), fund.rename("f")], axis=1, join="inner").dropna()
    r_cb, per_year = returns(both["b"])
    r_cf, _ = returns(both["f"])
    out["observations"] = int(len(r_cb))
    if len(both):
        out["from"], out["to"] = str(both.index.min()), str(both.index.max())
    if len(r_cb) < min_observations:
        return out
    active = r_cf - r_cb
    te = float(active.std(ddof=1) * np.sqrt(per_year))
    out["fund_volatility"] = float(r_cf.std(ddof=1) * np.sqrt(per_year))
    out["tracking_error"] = te
    out["active_return"] = float(active.mean() * per_year)
    out["information_ratio"] = out["active_return"] / te if te > 0 else None
    return out


def risk(procode: str, date_from=None, date_to=None) -> dict | None:
    """Realized risk of one benchmark over a window, against the house
    fund it is assigned to when there is one; None when it does not exist."""
    with get_connection() as conn:
        bench = definitions.benchmark_by_procode(conn, procode)
    if bench is None or bench["portfolio_type"] != definitions.PORTFOLIO_TYPE:
        return None
    df = levels(procode, date_from, date_to)
    own = pd.Series(df["level"].to_numpy(dtype=float), index=list(df["date"]))
    fund_levels, label = None, None
    house_series = _house_series(bench)
    if house_series:
        with get_connection() as conn:
            tail = _fms_tail(conn, house_series["series_id"])
        stitched = _fund_levels(spp._prices([house_series], date_from, date_to),
                                tail, date_from, date_to)
        if not stitched.empty:
            fund_levels = stitched
            label = f"{house_series['afp']} F{house_series['fund']}"
    return {"procode": procode, "fund": label, **risk_metrics(own, fund_levels)}


# ---- The Panel: rolling tracking error of every AFP against the index --------
# One line per AFP's fund of the type the index is assigned to: at each
# date, the tracking error of the last `window` daily returns, annualized
# the way risk_metrics() does (by the calendar days those returns span),
# so the last point of a line is the figure risk_metrics() gives for the
# same dates.

ROLLING_WINDOW_DEFAULT = 60
ROLLING_WINDOW_MIN, ROLLING_WINDOW_MAX = 5, 2520


def rolling_tracking_error(bench: pd.Series, fund: pd.Series, window: int) -> pd.Series:
    """
    Annualized tracking error over a moving window of `window` daily log
    returns, on the dates BOTH series quote; indexed by the date each
    window ends on. Empty while there are fewer returns than the window.
    PURE: two level series indexed by date.
    """
    both = pd.concat([bench.rename("b"), fund.rename("f")], axis=1, join="inner").dropna()
    both = both[(both["b"] > 0) & (both["f"] > 0)].sort_index()
    if len(both) <= window:
        return pd.Series(dtype=float)
    logs = np.log(both)
    active = (logs["f"].diff() - logs["b"].diff()).to_numpy()[1:]
    dates = list(both.index)
    spread = pd.Series(active).rolling(window).std(ddof=1).to_numpy()
    out = {}
    for i in range(window - 1, len(active)):
        # Returns i-window+1 .. i run from the level at dates[i-window+1]
        # to the one at dates[i+1].
        days = (pd.Timestamp(dates[i + 1]) - pd.Timestamp(dates[i - window + 1])).days
        if days > 0:
            out[dates[i + 1]] = float(spread[i] * np.sqrt(window / (days / 365.25)))
    return pd.Series(out, dtype=float)


def rolling_te(procode: str, window: int = ROLLING_WINDOW_DEFAULT,
               date_from=None, date_to=None) -> dict | None:
    """
    The rolling tracking error of every AFP's fund against one benchmark,
    over the dates asked for; the series are read from far enough back
    for the first date to have its whole window. None when the benchmark
    does not exist; no series when it is not assigned to a fund.
    """
    with get_connection() as conn:
        bench = definitions.benchmark_by_procode(conn, procode)
    if bench is None or bench["portfolio_type"] != definitions.PORTFOLIO_TYPE:
        return None
    fund = _fund_of(bench.get("assigned_procode"))
    out = {"procode": procode, "fund": fund, "window": window, "house": None, "series": []}
    if fund is None:
        return out
    out["house"] = spp.house()
    # Calendar days that hold `window` trading days, with room to spare.
    read_from = None
    if date_from:
        read_from = pd.Timestamp(str(date_from)).date() - dt.timedelta(days=window * 2 + 15)
    df = levels(procode, read_from, date_to)
    own = pd.Series(df["level"].to_numpy(dtype=float), index=list(df["date"]))
    reg = spp._registry(["valor_cuota"], funds=[fund])
    prices = spp._prices(reg, read_from, date_to)
    start = pd.Timestamp(str(date_from)).date() if date_from else None
    for s in reg:
        mine = prices[prices["series_id"] == s["series_id"]].sort_values("date")
        if mine.empty:
            continue
        line = rolling_tracking_error(
            own, pd.Series(mine["price"].astype(float).to_numpy(), index=list(mine["date"])), window)
        points = [[str(d), v] for d, v in line.items() if start is None or d >= start]
        out["series"].append({"afp": s["afp"], "house": s["afp"] == out["house"], "points": points})
    return out


# ---- The Panel: rolling alpha of the house fund, and where it stands ----------
# The house fund's return over the last `window` daily returns minus that
# of a reference - the index, or another AFP's fund of the same type - at
# each date; and the distribution of those figures over the dates shown,
# with the last one placed in it (standard deviations from the mean).
# The alpha is the plain difference of the two window returns, NOT
# annualized: a 60-day alpha is what was won or lost in those 60 days.

AGAINST_BENCHMARK = "benchmark"


def rolling_alpha_series(fund: pd.Series, ref: pd.Series, window: int) -> pd.Series:
    """
    Fund return minus reference return over a moving window of `window`
    daily returns, on the dates BOTH series quote; indexed by the date
    each window ends on. PURE: two level series indexed by date.
    """
    both = pd.concat([fund.rename("f"), ref.rename("b")], axis=1, join="inner").dropna()
    both = both[(both["f"] > 0) & (both["b"] > 0)].sort_index()
    if len(both) <= window:
        return pd.Series(dtype=float)
    change = both / both.shift(window) - 1.0
    return (change["f"] - change["b"]).dropna()


def distribution(values: pd.Series) -> dict:
    """
    Where the last value of a series stands among all of them: mean,
    standard deviation, the last value's distance from the mean in
    standard deviations and the share of values at or below it. PURE.
    """
    out = {"count": int(len(values)), "mean": None, "std": None, "last": None,
           "z": None, "percentile": None}
    if not len(values):
        return out
    last = float(values.iloc[-1])
    out.update(mean=float(values.mean()), last=last,
               percentile=float((values <= last).mean()))
    if len(values) >= 2:
        std = float(values.std(ddof=1))
        out["std"] = std
        if std > 0:
            out["z"] = (last - out["mean"]) / std
    return out


def rolling_alpha(procode: str, window: int = ROLLING_WINDOW_DEFAULT,
                  against: str = AGAINST_BENCHMARK, date_from=None, date_to=None) -> dict | None:
    """
    The rolling alpha of the house fund the benchmark is assigned to,
    against the benchmark itself or another AFP's fund of that type, over
    the dates asked for, with its distribution. None when the benchmark
    does not exist; ValueError for a reference that is neither.
    """
    with get_connection() as conn:
        bench = definitions.benchmark_by_procode(conn, procode)
    if bench is None or bench["portfolio_type"] != definitions.PORTFOLIO_TYPE:
        return None
    fund = _fund_of(bench.get("assigned_procode"))
    name = bench["display_name"] or procode
    out = {"procode": procode, "fund": fund, "window": window, "against": against,
           "house": None, "reference": None, "points": [],
           "options": [{"key": AGAINST_BENCHMARK, "label": name}],
           "stats": distribution(pd.Series(dtype=float))}
    if fund is None:
        return out
    house_name = spp.house()
    out["house"] = house_name
    reg = spp._registry(["valor_cuota"], funds=[fund])
    others = [s for s in reg if s["afp"] != house_name]
    out["options"] += [{"key": s["afp"], "label": f"{s['afp']} F{fund}"} for s in others]
    mine = [s for s in reg if s["afp"] == house_name]
    rival = [s for s in others if s["afp"] == against]
    if against != AGAINST_BENCHMARK and not rival:
        raise ValueError(f"'{against}' is neither the benchmark nor an AFP with a Fund {fund}.")
    if not mine:
        return out

    read_from = None
    if date_from:
        read_from = pd.Timestamp(str(date_from)).date() - dt.timedelta(days=window * 2 + 15)
    prices = spp._prices(mine + rival, read_from, date_to)

    def series_of(s):
        rows = prices[prices["series_id"] == s["series_id"]].sort_values("date")
        return pd.Series(rows["price"].astype(float).to_numpy(), index=list(rows["date"]))

    if rival:
        ref, out["reference"] = series_of(rival[0]), f"{against} F{fund}"
    else:
        df = levels(procode, read_from, date_to)
        ref = pd.Series(df["level"].to_numpy(dtype=float), index=list(df["date"]))
        out["reference"] = name
    line = rolling_alpha_series(series_of(mine[0]), ref, window)
    if date_from:
        line = line[line.index >= pd.Timestamp(str(date_from)).date()]
    out["points"] = [[str(d), float(v)] for d, v in line.items()]
    out["stats"] = distribution(line)
    return out


# ---- The Panel: the constituents behind the index ----------------------------
# The index is one line; what it is made of is several, and a hole in one
# of them does not show in the index - the chain carries the last quote
# forward and prints a level anyway. This read puts every constituent next
# to the index over the chart's window, priced the way the materialization
# prices it (conversion legs folded in, total return through the adjustment
# factors) and rebased with the index, and counts for each series the
# index dates it did not quote on and the stretches it went without a quote.

# A stretch between two quotes longer than this many calendar days is
# called out: a long weekend with a holiday on each side is 5.
LONG_GAP_DAYS = 5


def quote_gaps(quotes: list, grid: list, long_days: int = LONG_GAP_DAYS) -> dict:
    """
    How one series covers the index's dates. PURE.

    `quotes`: the dates the series has a price on, sorted (its history);
    `grid`: the index's dates in the window, sorted, not empty.

    quotes   the series' own quotes inside the window
    dates    the index's dates in the window
    carried  index dates the series did not quote on: the index priced it
             there with an earlier quote
    last     its last quote at or before the window's end
    behind_days  calendar days from that quote to the window's end
    longest  the longest stretch between two consecutive quotes that
             touches the window, {from, to, days, open}; `open` is the
             stretch from the last quote to the window's end, still running
    long_gaps    every such stretch of more than `long_days` days
    """
    start, end = grid[0], grid[-1]
    inside = [d for d in quotes if start <= d <= end]
    own = set(inside)
    before = [d for d in quotes if d < start]
    # A stretch that began before the window reaches into it unless the
    # series quotes on the window's first date.
    walk = ([before[-1]] if before and start not in own else []) + inside
    gaps = [{"from": a, "to": b, "days": (b - a).days, "open": False}
            for a, b in zip(walk, walk[1:])]
    last = walk[-1] if walk else None
    behind = (end - last).days if last is not None else None
    if behind:
        gaps.append({"from": last, "to": end, "days": behind, "open": True})
    longest = max(gaps, key=lambda g: g["days"]) if gaps else None
    return {"quotes": len(inside), "dates": len(grid),
            "carried": sum(1 for d in grid if d not in own),
            "last": last, "behind_days": behind, "longest": longest,
            "long_gaps": [g for g in gaps if g["days"] > long_days]}


def _gaps_json(g: dict) -> dict:
    def stretch(s):
        return None if s is None else {**s, "from": str(s["from"]), "to": str(s["to"])}
    return {**g, "last": str(g["last"]) if g["last"] else None,
            "longest": stretch(g["longest"]),
            "long_gaps": [stretch(s) for s in g["long_gaps"]]}


def rebased_line(prices: dict, factors: dict, grid: list, index: dict) -> list:
    """
    One constituent's total-return line over the index's window, on the
    index's scale. PURE.

    `prices`: {date: converted price}, `factors`: {ex_date: factor} (may
    be empty), `grid`: the index's dates in the window, `index`: {date:
    index value} on those dates. The line starts at the index's own value:
    on the window's first date, from the quote the index used there, or -
    for a series born inside the window - on its first quote, at the value
    the index had by then. Only the series' own quotes are points: a date
    it did not quote on is not drawn as if it had.
    """
    dates = sorted(prices)
    if not dates or not grid:
        return []
    start, end = grid[0], grid[-1]
    q0, p0 = materialize_module._quote_at(prices, dates, start)
    base = index[start]
    if p0 is None:
        inside = [d for d in dates if start <= d <= end]
        if not inside:
            return []
        q0, p0 = inside[0], prices[inside[0]]
        # The index value at or before that quote.
        at = [d for d in grid if d <= q0]
        base = index[at[-1]]
    if not p0:
        return []
    cum = materialize_module._cum_factors(factors) if factors else None
    out = []
    for d in dates:
        if d < start or d > end or d < q0:
            continue
        held = 1.0 / materialize_module._factor_between(cum, q0, d) if cum else 1.0
        out.append((d, prices[d] * held / p0 * base))
    return out


def constituents_panel(procode: str, date_from=None, date_to=None) -> dict | None:
    """
    The constituents of one benchmark over a window: the index rebased to
    100 on the window's first date, each constituent's line on that scale,
    and how each series - the constituents and the conversion legs - covers
    the index's dates. The baskets are those of the versions that price
    some date of the window; `current` marks the basket in force at its
    end. Both by the holdings struck, not by the declared dates: a version
    governs from the first date all its series have data, which can be
    later than its effective_from. None when the benchmark does not exist.
    """
    with get_connection() as conn:
        bench = definitions.benchmark_by_procode(conn, procode)
        if bench is None or bench["portfolio_type"] != definitions.PORTFOLIO_TYPE:
            return None
        out = {"procode": procode, "display_name": bench["display_name"] or procode,
               "from": None, "to": None, "long_gap_days": LONG_GAP_DAYS,
               "index": [], "constituents": [], "conversions": []}
        if bench["series_id"] is None:
            return out
        cur = conn.cursor()
        sql = "SELECT date, price FROM fact_prices WHERE series_id = %s"
        params: list = [bench["series_id"]]
        if date_from:
            sql += " AND date >= %s::date"
            params.append(str(date_from))
        if date_to:
            sql += " AND date <= %s::date"
            params.append(str(date_to))
        cur.execute(sql + " ORDER BY date", params)
        stored = [(r["date"], float(r["price"])) for r in cur.fetchall()]
        if not stored or not stored[0][1]:
            return out
        grid = [d for d, _ in stored]
        start, end = grid[0], grid[-1]
        index = {d: v / stored[0][1] * 100.0 for d, v in stored}
        out.update({"from": str(start), "to": str(end),
                    "index": [[str(d), index[d]] for d in grid]})

        touching = definitions.versions_between(conn, bench["portfolio_id"], start, end)
        if not touching:
            return out
        current = definitions.version_on(conn, bench["portfolio_id"], end)
        current_id = (current or touching[-1])["version_id"]
        # The basket in force goes last: the latest version that holds a
        # series names it.
        touching = [v for v in touching if v["version_id"] != current_id] + [
            v for v in touching if v["version_id"] == current_id]

        baskets: dict[tuple, dict] = {}
        for v in touching:
            for c in definitions.constituents(conn, v["version_id"]):
                key = (c["series_id"], c["fx_series_id"], c["fx_divisor_series_id"])
                is_current = v["version_id"] == current_id
                entry = baskets.setdefault(key, {"versions": []})
                # The latest version that holds it names it.
                entry.update({"c": c, "current": is_current,
                              "weight": float(c["weight"]) if is_current else None})
                entry["versions"].append(v["version_id"])

        price_cache: dict[int, dict] = {}

        def prices_of(series_id):
            if series_id not in price_cache:
                price_cache[series_id] = materialize_module._prices(conn, series_id)
            return price_cache[series_id]

        # The weights the basket has drifted to by the window's end: the
        # holdings of the last date, of the version that governs it.
        cur.execute(
            """
            SELECT entity_id, weight FROM fact_positions_model
            WHERE portfolio_id = %(pid)s
              AND date = (SELECT MAX(date) FROM fact_positions_model
                          WHERE portfolio_id = %(pid)s AND date <= %(end)s)
              AND version_id = %(version)s
            """, {"pid": bench["portfolio_id"], "end": end, "version": current_id})
        drifted = {r["entity_id"]: float(r["weight"]) for r in cur.fetchall()}

        legs: dict[tuple, dict] = {}
        for key, entry in baskets.items():
            c = entry["c"]
            raw = prices_of(c["series_id"])
            px = raw
            if c["fx_series_id"] is not None:
                px = materialize_module._convert(px, prices_of(c["fx_series_id"]))
                legs.setdefault((c["fx_series_id"], "multiplier"),
                                {"procode": c["fx_procode"], "used_by": []})["used_by"].append(c["label"])
            if c["fx_divisor_series_id"] is not None:
                px = materialize_module._convert(px, prices_of(c["fx_divisor_series_id"]), divide=True)
                legs.setdefault((c["fx_divisor_series_id"], "divisor"),
                                {"procode": c["fx_divisor_procode"], "used_by": []})["used_by"].append(c["label"])
            line = rebased_line(px, materialize_module._factors(conn, c["entity_id"]), grid, index)
            out["constituents"].append({
                "key": "-".join(str(k or 0) for k in key),
                "label": c["label"], "series_id": c["series_id"], "procode": c["procode"],
                "field": c["field"], "source": c["source"],
                "fx_procode": c["fx_procode"], "fx_divisor_procode": c["fx_divisor_procode"],
                "current": entry["current"], "weight": entry["weight"],
                "weight_now": drifted.get(c["entity_id"]) if entry["current"] else None,
                "versions": entry["versions"],
                "points": [[str(d), v] for d, v in line],
                "gaps": _gaps_json(quote_gaps(sorted(raw), grid)),
            })
        info = _series_labels(conn, sorted({sid for sid, _ in legs}))
        for (sid, role), leg in sorted(legs.items(), key=lambda kv: (kv[1]["procode"] or "", kv[0][1])):
            meta = info.get(sid, {})
            out["conversions"].append({
                "series_id": sid, "role": role, "procode": leg["procode"],
                "field": meta.get("field"), "source": meta.get("source"),
                "used_by": sorted(set(leg["used_by"])),
                "gaps": _gaps_json(quote_gaps(sorted(prices_of(sid)), grid)),
            })
    # The basket in force first, heaviest first; then what earlier versions held.
    out["constituents"].sort(key=lambda c: (not c["current"], -(c["weight"] or 0.0), c["label"]))
    return out


# ---- The Registry: preview of a basket not saved yet -------------------------
# What the operator is building, before it becomes a version: each series
# with the conversion applied to it, and the index those converted prices
# chain into, day by day. Nothing is written. The arithmetic is the
# materialization's own (_convert, chain), so the preview and the rebuilt
# series cannot disagree; only the start differs - the preview is struck
# at base 100 on the first date of its window, on its own, not chained to
# the benchmark's earlier versions.

PREVIEW_LOOKBACK_DAYS = 365


def _series_labels(conn, series_ids: list[int]) -> dict[int, dict]:
    if not series_ids:
        return {}
    cur = conn.cursor()
    cur.execute(
        """
        SELECT sr.series_id, sr.entity_id, sr.field, sr.source, e.procode
        FROM series_registry sr JOIN dim_entity e ON e.entity_id = sr.entity_id
        WHERE sr.series_id = ANY(%s)
        """, (series_ids,))
    return {r["series_id"]: r for r in cur.fetchall()}


def _optional_id(value) -> int | None:
    return int(value) if value not in (None, "") else None


def preview(payload: dict) -> dict:
    """
    The basket in the editor as it would price: per constituent the raw
    series, the conversion and the converted price; and the index struck
    at 100 on the first date of the window on which every constituent
    has a converted price, with its daily change. `rows` newest first.

    `rebalance`: "manual" (the weights are struck on the first date and
    drift with prices), "daily" (they are restored on every date, so each
    day's change is the weighted sum of the constituents' changes) or
    another frequency of fixed weights ("monthly", "quarterly",
    "semiannual", "annual": restored on the first day of each) - what the editor can save, priced
    by the same code. Anything else reads as "manual".

    Weights are normalized by their sum, so a half-typed basket still
    previews; `weights_ok` says whether they sum to 1 or 100 as a saved
    version must. A constituent without a weight, or without prices,
    leaves the index out and `problem` says why - the series table shows
    either way.
    """
    wanted = payload.get("constituents") or []
    limit = int(payload.get("rows") or 30)
    frequency = payload.get("rebalance")
    if frequency not in definitions.FREQUENCIES:
        frequency = None
    out = {"constituents": [], "rows": [], "start": None, "end": None, "dates": 0,
           "weights_ok": False, "problem": None, "rebalance": frequency or "manual"}
    if not wanted:
        return out

    legs = []
    for c in wanted:
        legs.append({"label": str(c.get("label") or "").strip() or f"series {c.get('series_id')}",
                     "series_id": int(c["series_id"]),
                     "fx": _optional_id(c.get("fx_series_id")),
                     "div": _optional_id(c.get("fx_divisor_series_id")),
                     "weight": c.get("weight")})

    with get_connection() as conn:
        ids = sorted({i for leg in legs for i in (leg["series_id"], leg["fx"], leg["div"])
                      if i is not None})
        info = _series_labels(conn, ids)
        missing = [i for i in ids if i not in info]
        if missing:
            raise ValueError(f"Series {missing[0]} does not exist.")
        prices = {i: materialize_module._prices(conn, i) for i in ids}
        factors = {leg["series_id"]: materialize_module._factors(
            conn, info[leg["series_id"]]["entity_id"]) for leg in legs}

    for leg in legs:
        raw = prices[leg["series_id"]]
        px = raw
        if leg["fx"] is not None:
            px = materialize_module._convert(px, prices[leg["fx"]])
        if leg["div"] is not None:
            px = materialize_module._convert(px, prices[leg["div"]], divide=True)
        leg["raw"], leg["converted"] = raw, px
        meta = info[leg["series_id"]]
        out["constituents"].append({
            "label": leg["label"], "series_id": leg["series_id"],
            "procode": meta["procode"], "field": meta["field"], "source": meta["source"],
            "fx_procode": info[leg["fx"]]["procode"] if leg["fx"] is not None else None,
            "fx_divisor_procode": info[leg["div"]]["procode"] if leg["div"] is not None else None,
            "points": len(raw), "converted_points": len(px),
            "from": str(min(px)) if px else None, "to": str(max(px)) if px else None,
        })

    empty = [leg["label"] for leg in legs if not leg["converted"]]
    if empty:
        out["problem"] = (f"No converted prices for {', '.join(empty)}: the series or its "
                          "conversion has no data.")
        return out
    try:
        weights = [float(leg["weight"]) for leg in legs]
    except (TypeError, ValueError):
        weights = []
    if len(weights) != len(legs) or any(w <= 0 for w in weights):
        out["problem"] = "Give every constituent a weight greater than zero to see the index."
        return out
    total = sum(weights)
    out["weights_ok"] = abs(total - 1.0) < 1e-6 or abs(total - 100.0) < 1e-4

    # The window: the last year of quotes, from the first date on which
    # every constituent already has a converted price.
    last = max(max(leg["converted"]) for leg in legs)
    start = max(max(min(leg["converted"]) for leg in legs),
                last - pd.Timedelta(days=PREVIEW_LOOKBACK_DAYS).to_pytimedelta())
    period = {"from": start,
              "method": "fixed_weights" if frequency else "buy_and_hold",
              "rebalance_frequency": frequency,
              "constituents": [
        {"label": leg["label"], "weight": w / total, "prices": leg["converted"],
         "factors": factors[leg["series_id"]], "series_id": leg["series_id"]}
        for leg, w in zip(legs, weights)]}
    try:
        chained = materialize_module.chain(materialize_module.expand_fixed_weights([period]))
    except ValueError as exc:
        out["problem"] = str(exc)
        return out

    raw_dates = {leg["series_id"]: sorted(leg["raw"]) for leg in legs}
    rows, previous = [], None
    for r in chained:
        day = r["date"]
        cells = []
        for h in r["holdings"]:
            sid = h["constituent"]["series_id"]
            _, raw_px = materialize_module._quote_at(prices[sid], raw_dates[sid], day)
            cells.append({"raw": raw_px, "converted": h["price"],
                          "factor": (h["price"] / raw_px) if raw_px else None,
                          "weight": h["weight"]})
        rows.append({"date": str(day), "level": r["level"],
                     "change": (r["level"] / previous - 1.0) if previous else None,
                     "legs": cells})
        previous = r["level"]
    out.update({"start": str(chained[0]["date"]), "end": str(chained[-1]["date"]),
                "dates": len(rows), "rows": rows[::-1][:limit]})
    return out
