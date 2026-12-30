-- diagnose_benchmark_levels.sql
-- ---------------------------------------------------------------
-- The arithmetic behind a benchmark's level, read back from what the
-- materializer stored, to contrast with a hand calculation.
-- DBeaver binds :procode, :date_from and :date_to.
--
-- How the level is built (analytics/benchmark/materialize.py):
--   level(d) = SUM over constituents of units * price
--   price    = raw series price * FX series level / FX divisor series
--              level (each side when the constituent has it), all
--              forward-filled onto the date
--   units    = weight * level / price at the strike, then FIXED until
--              the next strike. They change only when
--                - a new version takes over (version_id changes),
--                - a fixed_weights basket re-strikes: the 1st calendar
--                  day of the month / quarter / half-year / year, not the last
--                  business day,
--                - the constituent quotes ex-dividend or ex-split:
--                  units / factor (the dividend is reinvested in the
--                  paying constituent, so the level is TOTAL return).
--   A handover date belongs to the OLD basket: that day's return is
--   the old holdings'; the row stored for the date shows the NEW
--   holdings, struck at that level (end-of-day).
--
-- Usual reasons a hand calculation differs:
--   - price return by hand vs total return here (factor_today);
--   - weights re-applied daily or monthly by hand vs drifting
--     (buy_and_hold) here;
--   - rebalance on the last business day by hand vs the 1st here;
--   - return of a day computed with that day's weights instead of
--     the previous day's (query 3 uses the previous day's);
--   - an FX or price gap forward-filled here (raw_price / fx_price /
--     fx_divisor_price NULL on the date) vs skipped or interpolated by
--     hand.
-- ---------------------------------------------------------------

-- 1. Level per date, with the checks: sum_mv = level, sum_weight = 1.
WITH bench AS (
    SELECT portfolio_id, parent_entity_id
    FROM dim_portfolio
    WHERE procode = :procode AND portfolio_type = 'benchmark'
),
lvl AS (
    SELECT p.date, p.price AS level,
           p.price / NULLIF(LAG(p.price) OVER (ORDER BY p.date), 0) - 1 AS daily_return
    FROM fact_prices p
    JOIN series_registry sr ON sr.series_id = p.series_id
    JOIN bench b            ON b.parent_entity_id = sr.entity_id
    WHERE sr.source = 'model' AND sr.field = 'PX_LAST'
),
held AS (
    SELECT m.date, MAX(m.version_id) AS version_id, COUNT(*) AS constituents,
           SUM(m.market_value_pen) AS sum_mv, SUM(m.weight) AS sum_weight
    FROM vw_positions_model_current m
    JOIN bench b USING (portfolio_id)
    GROUP BY m.date
)
SELECT l.date, l.level, l.daily_return,
       h.version_id, h.constituents, h.sum_mv, h.sum_weight
FROM lvl l
LEFT JOIN held h USING (date)
WHERE l.date BETWEEN :date_from AND :date_to
ORDER BY l.date;

-- 2. Holdings behind each level. units_ratio = 1 means held; anything
--    else is a re-strike, a version change, or an ex-date (1 / factor).
--    raw_price / fx_price / fx_divisor_price are NULL when the date had
--    no quote and the last one was carried forward. converted_price is
--    raw * fx / fx_divisor on the dates all the sides quote, to set
--    against price.
WITH bench AS (
    SELECT portfolio_id FROM dim_portfolio
    WHERE procode = :procode AND portfolio_type = 'benchmark'
),
h AS (
    SELECT m.*,
           LAG(m.units)  OVER w AS units_prev,
           LAG(m.price)  OVER w AS price_prev,
           LAG(m.weight) OVER w AS weight_prev
    FROM vw_positions_model_current m
    JOIN bench b USING (portfolio_id)
    WINDOW w AS (PARTITION BY m.entity_id ORDER BY m.date)
),
factors AS (
    SELECT entity_id, date, EXP(SUM(LN(factor))) AS factor
    FROM fact_adjustment_factors
    WHERE source = 'bloomberg'
    GROUP BY entity_id, date
)
SELECT h.date, h.version_id, bc.label, e.procode,
       h.units, h.price, h.market_value_pen, h.weight,
       raw.price                               AS raw_price,
       fx.price                                AS fx_price,
       fxd.price                               AS fx_divisor_price,
       raw.price * CASE WHEN bc.fx_series_id IS NULL THEN 1 ELSE fx.price END
                 / NULLIF(CASE WHEN bc.fx_divisor_series_id IS NULL THEN 1
                               ELSE fxd.price END, 0)
                                               AS converted_price,
       f.factor                                AS factor_today,
       h.units / NULLIF(h.units_prev, 0)       AS units_ratio,
       h.price / NULLIF(h.price_prev, 0) - 1   AS price_return,
       h.weight_prev
FROM h
JOIN dim_entity e             ON e.entity_id = h.entity_id
JOIN benchmark_constituent bc ON bc.version_id = h.version_id
JOIN series_registry sr       ON sr.series_id = bc.series_id AND sr.entity_id = h.entity_id
LEFT JOIN fact_prices raw     ON raw.series_id = bc.series_id AND raw.date = h.date
LEFT JOIN fact_prices fx      ON fx.series_id = bc.fx_series_id AND fx.date = h.date
LEFT JOIN fact_prices fxd     ON fxd.series_id = bc.fx_divisor_series_id AND fxd.date = h.date
LEFT JOIN factors f           ON f.entity_id = h.entity_id AND f.date = h.date
WHERE h.date BETWEEN :date_from AND :date_to
ORDER BY h.date, bc.label;

-- 3. The daily return rebuilt from the holdings: each constituent's
--    previous-day market value carried at today's price and units.
--    rebuilt_return should equal daily_return of query 1 on every date
--    without a handover (on a handover date the stored holdings are
--    already the new basket's, so the rebuild does not apply).
WITH bench AS (
    SELECT portfolio_id FROM dim_portfolio
    WHERE procode = :procode AND portfolio_type = 'benchmark'
),
h AS (
    SELECT m.date, m.entity_id, m.version_id, m.market_value_pen,
           LAG(m.market_value_pen) OVER w AS mv_prev,
           LAG(m.version_id)       OVER w AS version_prev
    FROM vw_positions_model_current m
    JOIN bench b USING (portfolio_id)
    WINDOW w AS (PARTITION BY m.entity_id ORDER BY m.date)
)
SELECT date,
       SUM(market_value_pen) / NULLIF(SUM(mv_prev), 0) - 1 AS rebuilt_return,
       BOOL_OR(version_id IS DISTINCT FROM version_prev)   AS version_changed
FROM h
WHERE date BETWEEN :date_from AND :date_to
GROUP BY date
ORDER BY date;
