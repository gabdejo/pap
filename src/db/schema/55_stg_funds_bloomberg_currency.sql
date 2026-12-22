-- 55_stg_funds_bloomberg_currency.sql
-- ---------------------------------------------------------------
-- Staging for the look-through currency breakdown of held funds, as
-- Bloomberg's BQL returns it through the Excel add-in (BQL is not
-- entitled on the Desktop API). Loaded by
-- pipelines/funds/bloomberg/currency/extract.py.
--
-- One row per DISTINCT row BQL has ever returned, same policy as
-- stg_prices_bloomberg_dividends (47): a snapshot is re-pulled every
-- week, so the UNIQUE key is the full row - an unchanged row is
-- skipped, a revised weight lands as a NEW row next to the old one.
-- loaded_at is "first seen"; the current set is
-- fact_fund_currency_weights (56).
--
--   date        the as-of date ASKED for (holdings(..., dates=)), not
--               the fund's own reporting date, which BQL does not return
--   crncy       exactly as returned: quote currencies, so minor units
--               appear as their own codes (GBp, ZAr). 'N/A' = the
--               bucket BQL returned without a currency.
--   weight_pct  percentage points, as returned
-- ---------------------------------------------------------------

CREATE TABLE IF NOT EXISTS stg_funds_bloomberg_currency (
    parsekyable  TEXT NOT NULL,
    date         DATE NOT NULL,
    crncy        TEXT NOT NULL,
    weight_pct   DOUBLE PRECISION NOT NULL,
    loaded_at    TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    UNIQUE (parsekyable, date, crncy, weight_pct)
);

CREATE INDEX IF NOT EXISTS idx_stg_funds_bloomberg_currency_loaded_at
    ON stg_funds_bloomberg_currency (loaded_at);
