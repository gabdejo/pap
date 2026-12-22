-- 56_fact_fund_currency_weights.sql
-- ---------------------------------------------------------------
-- Look-through currency composition of a held fund: the CURRENT set,
-- one row per (fund entity, as-of date, currency, source).
--
-- weight is a FRACTION of the fund (BQL's percentage points / 100),
-- stored as published and NOT renormalised: a fund's rows may sum to
-- less than 1 (holdings without a currency) or more (leverage). The
-- pipeline warns when the sum is off; consumers decide what to do
-- with the remainder.
--
-- currency is the ISO code of the holdings' QUOTE currency with minor
-- units folded into their major (GBp -> GBP, ZAr -> ZAR): a weight is
-- unit-free, so pence and pounds are the same exposure.
--
-- Keyed on entity_id, like fact_adjustment_factors (48): the breakdown
-- belongs to the instrument, not to a price series.
--
-- A snapshot is REPLACED on re-pull (delete + insert per entity/date),
-- so a currency Bloomberg drops from a restated snapshot disappears
-- here too. The revision trail is the staging table (55).
-- ---------------------------------------------------------------

CREATE TABLE IF NOT EXISTS fact_fund_currency_weights (
    entity_id  INTEGER NOT NULL REFERENCES dim_entity (entity_id),
    date       DATE NOT NULL,
    currency   TEXT NOT NULL,
    weight     DOUBLE PRECISION NOT NULL,
    source     TEXT NOT NULL,
    loaded_at  TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,

    PRIMARY KEY (entity_id, date, currency, source)
);

CREATE INDEX IF NOT EXISTS idx_fact_fund_currency_weights_date
    ON fact_fund_currency_weights (date);
