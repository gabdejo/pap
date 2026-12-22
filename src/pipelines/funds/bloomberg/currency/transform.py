# src/pipelines/funds/bloomberg/currency/transform.py
# ---------------------------------------------------------------
# Pure transform: BQL currency rows -> fact_fund_currency_weights shape.
#
#   - parsekyable -> entity_id through the map run.py built
#   - crncy is upper-cased, which folds Bloomberg's minor-unit quote
#     currencies into their major (GBp -> GBP, ZAr -> ZAR, ILs -> ILS).
#     A weight has no unit, so the two are summed.
#   - anything that is not a three-letter code (the 'N/A' bucket) is
#     DROPPED and logged; it shows up as a fund whose weights fall short
#   - percentage points -> fraction
#
# Weights are not renormalised. A fund whose fractions sum outside
# 1 +/- SUM_TOLERANCE is logged, still loaded.
# ---------------------------------------------------------------

import logging

import pandas as pd

logger = logging.getLogger(__name__)

SOURCE = "bloomberg"
COLUMNS = ["entity_id", "date", "currency", "weight", "source"]
SUM_TOLERANCE = 0.02


def transform_weights(raw_df: pd.DataFrame, entity_by_ticker: dict[str, int]) -> pd.DataFrame:
    """Returns [entity_id, date, currency, weight, source]."""
    if raw_df.empty:
        return pd.DataFrame(columns=COLUMNS)

    df = raw_df.copy()
    df["entity_id"] = df["parsekyable"].map(entity_by_ticker)
    df = df[df["entity_id"].notna()].copy()
    df["entity_id"] = df["entity_id"].astype(int)

    df["currency"] = df["crncy"].str.strip().str.upper()
    bad = ~df["currency"].str.fullmatch(r"[A-Z]{3}")
    if bad.any():
        logger.warning(f"{bad.sum()} rows without a currency code dropped "
                       f"({df.loc[bad, 'weight_pct'].sum():.2f} pct points in total).")
    df = df[~bad]
    if df.empty:
        return pd.DataFrame(columns=COLUMNS)

    df["weight"] = df["weight_pct"] / 100.0
    out = (
        df.groupby(["entity_id", "date", "currency"], as_index=False)["weight"].sum()
        .assign(source=SOURCE)
    )

    totals = out.groupby(["entity_id", "date"])["weight"].sum()
    off = totals[(totals - 1.0).abs() > SUM_TOLERANCE]
    if not off.empty:
        ticker_of = {v: k for k, v in entity_by_ticker.items()}
        detail = ", ".join(f"{ticker_of.get(e, e)}={t:.3f}" for (e, _), t in off.items())
        logger.warning(f"{len(off)} funds whose currency weights do not sum to 1: {detail}")

    logger.info(f"funds currency transform: {len(out)} weights for {out['entity_id'].nunique()} funds.")
    return out[COLUMNS]
