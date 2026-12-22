# src/pipelines/funds/bloomberg/currency/run.py
# ---------------------------------------------------------------
# Entry point for the look-through currency breakdown of held funds.
#
# Universe, per as-of date: every security held by any portfolio on the
# last positions date on or before it that (a) Bloomberg enrichment
# classified as a fund (has a dim_security_fund row) and (b) has a
# current Bloomberg parsekyable.
#
# Dates: explicit end-of-period dates, or by default the last calendar
# month-end. The date is passed to BQL's holdings(dates=) and stamped
# on the rows as asked; BQL answers with the latest filing on or before
# it and does not say which.
#
# Safe to re-run: a snapshot is replaced, unchanged staging rows are
# skipped. The scheduler re-pulls the last month-end weekly so a filing
# published late is picked up.
# ---------------------------------------------------------------

import logging
from datetime import date, timedelta

from src.db.connection import get_connection
from src.pipelines.funds.bloomberg.currency.extract import extract_weights, load_stg_weights
from src.pipelines.funds.bloomberg.currency.loader import load_weights
from src.pipelines.funds.bloomberg.currency.transform import transform_weights

logger = logging.getLogger(__name__)


def last_month_end(today: date | None = None) -> date:
    return (today or date.today()).replace(day=1) - timedelta(days=1)


def run(dates: list[date] | None = None, tickers: list[str] | None = None) -> dict:
    """
    :param dates: as-of dates to snapshot. Default: the last month-end.
    :param tickers: restrict the universe to these parsekyables.
    :return: {as-of date: the loader's counts, or None when nothing loaded}.
    """
    dates = dates or [last_month_end()]
    logger.info(f"=== funds/bloomberg/currency run started | dates={[str(d) for d in dates]} ===")

    results = {}
    for as_of in dates:
        with get_connection() as conn:
            entity_by_ticker = _universe(conn, as_of, tickers)
        if not entity_by_ticker:
            logger.warning(f"{as_of}: no held funds with a Bloomberg ticker.")
            results[as_of] = None
            continue
        logger.info(f"{as_of}: {len(entity_by_ticker)} held funds.")

        raw_df = extract_weights(sorted(entity_by_ticker), as_of)
        weights = transform_weights(raw_df, entity_by_ticker)
        if weights.empty:
            logger.warning(f"{as_of}: nothing to load.")
            results[as_of] = None
            continue

        with get_connection() as conn:
            load_stg_weights(conn, raw_df)
            results[as_of] = load_weights(conn, weights)

    logger.info("=== funds/bloomberg/currency run complete ===")
    return results


def _universe(conn, as_of: date, tickers: list[str] | None) -> dict[str, int]:
    """{parsekyable: entity_id} of the funds held on or just before as_of."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT DISTINCT bbg.id_value AS parsekyable, s.security_entity_id AS entity_id
        FROM fact_positions_securities s
        JOIN dim_security ds      ON ds.entity_id = s.security_entity_id
        JOIN dim_security_fund f  ON f.security_id = ds.security_id
        JOIN vw_entity_identifier_current bbg
               ON  bbg.entity_id = s.security_entity_id
               AND bbg.id_type = 'parsekyable' AND bbg.source = 'bloomberg'
        WHERE s.date = (SELECT MAX(date) FROM fact_positions_securities WHERE date <= %s)
        """,
        (as_of,),
    )
    wanted = {t.strip().upper() for t in tickers} if tickers else None
    return {
        r["parsekyable"]: r["entity_id"]
        for r in cur.fetchall()
        if wanted is None or r["parsekyable"].upper() in wanted
    }
