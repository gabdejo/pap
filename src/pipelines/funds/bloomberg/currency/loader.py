# src/pipelines/funds/bloomberg/currency/loader.py
# ---------------------------------------------------------------
# Replaces fact_fund_currency_weights snapshots with the ones just
# pulled: per (entity, date) present in the frame, delete the stored
# rows and insert the new ones, inside the caller's transaction.
#
# Only snapshots that came back are touched, so a fund whose query
# failed keeps what it had.
# ---------------------------------------------------------------

import logging

import pandas as pd

from src.pipelines.funds.bloomberg.currency.transform import SOURCE

logger = logging.getLogger(__name__)


def load_weights(conn, df: pd.DataFrame) -> dict:
    """Returns {'snapshots', 'rows'}."""
    snapshots = rows = 0
    for (entity_id, day), group in df.groupby(["entity_id", "date"]):
        conn.execute(
            "DELETE FROM fact_fund_currency_weights WHERE entity_id = %s AND date = %s AND source = %s",
            (int(entity_id), day, SOURCE),
        )
        for _, row in group.iterrows():
            conn.execute(
                """
                INSERT INTO fact_fund_currency_weights (entity_id, date, currency, weight, source)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (int(entity_id), day, row["currency"], float(row["weight"]), SOURCE),
            )
            rows += 1
        snapshots += 1

    logger.info(f"fact_fund_currency_weights: {snapshots} snapshots replaced, {rows} rows.")
    return {"snapshots": snapshots, "rows": rows}
