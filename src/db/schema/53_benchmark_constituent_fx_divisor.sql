-- 53_benchmark_constituent_fx_divisor.sql
-- ---------------------------------------------------------------
-- Adds fx_divisor_series_id to benchmark_constituent.
--
-- The conversion of a constituent into the index currency was one
-- series whose level MULTIPLIES the price (fx_series_id). A quote that
-- runs the other way (PEN per USD when USD per PEN is needed) or a
-- conversion that is a ratio of two series (ACWI / QQQ) needs a
-- divisor. The factor applied to the constituent's price is now
--
--     level(fx_series_id) / level(fx_divisor_series_id)
--
-- with a missing side read as 1: only fx_series_id is the conversion
-- as before, only fx_divisor_series_id is 1 / series, both is a ratio.
--
-- The table was created by 42_benchmark_constituent.sql, so a CREATE
-- TABLE IF NOT EXISTS cannot add the column on a database that already
-- has it. Re-runnable. Existing rows keep NULL: no conversion changes.
-- ---------------------------------------------------------------

ALTER TABLE benchmark_constituent
    ADD COLUMN IF NOT EXISTS fx_divisor_series_id INTEGER
        REFERENCES series_registry (series_id);
