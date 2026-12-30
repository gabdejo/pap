# tests/analytics/benchmark/test_delete.py
# ---------------------------------------------------------------
# Removing a benchmark (removal.delete_benchmark): the fund link,
# the versions with their constituents, the level series with its
# prices, the portfolio and the index entity all go, and nothing else
# does. Needs a scratch PostgreSQL database (PAP_TEST_DBNAME) and is
# SKIPPED without one - same contract as test_assignment.py.
# ---------------------------------------------------------------

import datetime as dt
import os

import psycopg
import pytest
from psycopg.rows import dict_row

from src.db.bootstrap import create_schema
from src.db.queries import get_or_create_entity_id
from src.pipelines.analytics.benchmark import definitions, removal
from src.pipelines.analytics.benchmark.materialize import SOURCE_MODEL

DBNAME = os.environ.get("PAP_TEST_DBNAME")
pytestmark = pytest.mark.skipif(
    not DBNAME, reason="set PAP_TEST_DBNAME to a scratch database to run the DB tests")


@pytest.fixture
def conn():
    from src.shared.config_pg import get_db_config
    cfg = {**get_db_config(), "dbname": DBNAME}
    connection = psycopg.connect(
        host=cfg["host"], port=cfg["port"], dbname=cfg["dbname"],
        user=cfg["user"], password=cfg["password"], row_factory=dict_row)
    try:
        create_schema(connection)
        yield connection
    finally:
        connection.rollback()
        connection.close()


def _count(conn, sql, *params):
    cur = conn.cursor()
    cur.execute(sql, params)
    return cur.fetchone()["n"]


def test_delete_removes_the_benchmark_and_everything_on_it(conn):
    gone = definitions.ensure_benchmark(conn, "TEST_GONE", "Goes away")
    stays = definitions.ensure_benchmark(conn, "TEST_STAYS", "Stays")
    fund = get_or_create_entity_id(conn, "SPP_TEST_F2", "fund", name="Test Fondo 2")
    definitions.assign(conn, gone["portfolio_id"], fund)
    definitions.assign(conn, stays["portfolio_id"], fund)
    # A version with one constituent (the other benchmark's own series
    # serves as a constituent), and two levels of the series.
    definitions.add_version(
        conn, gone["portfolio_id"], effective_from=dt.date(2026, 1, 2),
        method="buy_and_hold", change_type="initial", reason="test",
        constituents=[{"label": "x", "series_id": stays["series_id"], "weight": 100}])
    cur = conn.cursor()
    for day, level in ((dt.date(2026, 1, 2), 100.0), (dt.date(2026, 1, 5), 101.0)):
        cur.execute("INSERT INTO fact_prices (series_id, date, price, source) VALUES (%s, %s, %s, %s)",
                    (gone["series_id"], day, level, SOURCE_MODEL))

    result = removal.delete_benchmark(conn, gone["portfolio_id"])

    assert result["procode"] == "TEST_GONE"
    assert result["removed"]["dim_portfolio"] == 1
    assert result["removed"]["dim_benchmark_version"] == 1
    assert result["removed"]["benchmark_constituent"] == 1
    assert result["removed"]["fact_prices"] == 2
    assert result["removed"]["benchmark_assignment"] == 1
    assert definitions.benchmark_by_procode(conn, "TEST_GONE") is None
    assert _count(conn, "SELECT COUNT(*) AS n FROM series_registry WHERE series_id = %s",
                  gone["series_id"]) == 0
    assert _count(conn, "SELECT COUNT(*) AS n FROM dim_entity WHERE entity_id = %s",
                  gone["entity_id"]) == 0
    # The other benchmark, its link and the fund entity are untouched.
    other = definitions.benchmark_by_procode(conn, "TEST_STAYS")
    assert other is not None and other["assigned_entity_id"] == fund
    assert _count(conn, "SELECT COUNT(*) AS n FROM dim_entity WHERE entity_id = %s", fund) == 1


def test_delete_refuses_a_benchmark_another_one_holds(conn):
    held = definitions.ensure_benchmark(conn, "TEST_HELD", "Held")
    holder = definitions.ensure_benchmark(conn, "TEST_HOLDER", "Holder")
    definitions.add_version(
        conn, holder["portfolio_id"], effective_from=dt.date(2026, 1, 2),
        method="buy_and_hold", change_type="initial", reason="test",
        constituents=[{"label": "x", "series_id": held["series_id"], "weight": 100}])

    with pytest.raises(removal.BenchmarkInUse, match="Holder"):
        removal.delete_benchmark(conn, held["portfolio_id"])
    assert definitions.benchmark_by_procode(conn, "TEST_HELD") is not None

    # The holder goes first, then the held one can.
    removal.delete_benchmark(conn, holder["portfolio_id"])
    removal.delete_benchmark(conn, held["portfolio_id"])
    assert definitions.benchmark_by_procode(conn, "TEST_HELD") is None


def test_delete_refuses_an_unknown_benchmark(conn):
    with pytest.raises(LookupError):
        removal.delete_benchmark(conn, 999_999)


def _rows_holding(conn, column_like: str, value: int) -> dict:
    """{table.column: rows} over every base table of the schema with a
    column whose name ends in `column_like` and holds `value`."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT c.table_name, c.column_name
        FROM information_schema.columns c
        JOIN information_schema.tables t
          ON t.table_schema = c.table_schema AND t.table_name = c.table_name
        WHERE c.table_schema = current_schema() AND t.table_type = 'BASE TABLE'
          AND c.column_name LIKE %s AND c.data_type IN ('integer', 'bigint')
        """, ("%" + column_like,))
    found = {}
    for r in cur.fetchall():
        n = _count(conn, f'SELECT COUNT(*) AS n FROM "{r["table_name"]}" '
                         f'WHERE "{r["column_name"]}" = %s', value)
        if n:
            found[f'{r["table_name"]}.{r["column_name"]}'] = n
    return found


def test_a_rebuilt_benchmark_leaves_no_row_anywhere_once_removed(conn):
    """The removal lists its tables by hand; this looks in ALL of them, so
    a table added later that holds a benchmark's rows fails here."""
    from src.pipelines.analytics.benchmark.materialize import materialize

    asset = get_or_create_entity_id(conn, "TEST_ASSET", "security", name="Asset")
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO series_registry (entity_id, field, domain, source, frequency, status) "
        "VALUES (%s, 'PX_LAST', 'prices', 'test', 'daily', 'active') RETURNING series_id",
        (asset,))
    asset_series = cur.fetchone()["series_id"]
    for day, px in ((dt.date(2026, 1, 2), 10.0), (dt.date(2026, 1, 5), 11.0),
                    (dt.date(2026, 1, 6), 12.0)):
        cur.execute("INSERT INTO fact_prices (series_id, date, price, source) "
                    "VALUES (%s, %s, %s, 'test')", (asset_series, day, px))
    fund = get_or_create_entity_id(conn, "SPP_TEST_F3", "fund", name="Test Fondo 3")

    bench = definitions.ensure_benchmark(conn, "TEST_FULL", "Full")
    definitions.assign(conn, bench["portfolio_id"], fund)
    first = definitions.add_version(
        conn, bench["portfolio_id"], effective_from=dt.date(2026, 1, 2),
        method="buy_and_hold", change_type="initial", reason="test",
        constituents=[{"label": "a", "series_id": asset_series, "weight": 1}])
    second = definitions.add_version(
        conn, bench["portfolio_id"], effective_from=dt.date(2026, 1, 5),
        method="buy_and_hold", change_type="rebalance", reason="test",
        supersedes_version_id=first,
        constituents=[{"label": "a", "series_id": asset_series, "weight": 1}])
    materialize(conn, bench["portfolio_id"])
    assert _rows_holding(conn, "portfolio_id", bench["portfolio_id"])       # it is there

    removal.delete_benchmark(conn, bench["portfolio_id"])

    assert _rows_holding(conn, "portfolio_id", bench["portfolio_id"]) == {}
    assert _rows_holding(conn, "series_id", bench["series_id"]) == {}
    assert _rows_holding(conn, "entity_id", bench["entity_id"]) == {}
    for version_id in (first, second):
        assert _rows_holding(conn, "version_id", version_id) == {}
    # What it was built from stays: the asset, its prices, the fund.
    assert _count(conn, "SELECT COUNT(*) AS n FROM fact_prices WHERE series_id = %s",
                  asset_series) == 3
    assert _count(conn, "SELECT COUNT(*) AS n FROM dim_entity WHERE entity_id = %s", fund) == 1
    # And the code is free again: a new benchmark can take it.
    again = definitions.ensure_benchmark(conn, "TEST_FULL", "Full again")
    assert again["portfolio_id"] != bench["portfolio_id"]


# ---- A benchmark the Risk page has measured a fund against ---------------------

def test_delete_takes_the_tracking_error_measured_against_it(conn):
    bench = definitions.ensure_benchmark(conn, "TEST_TE", "Measured against")
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO dim_portfolio (procode, source, display_name, portfolio_type, base_currency, status) "
        "VALUES ('TEST_TE_FUND', 'fms', 'A fund', 'own_account', 'PEN', 'active') RETURNING portfolio_id")
    fund_portfolio = cur.fetchone()["portfolio_id"]
    cur.execute(
        "INSERT INTO fact_tracking_error (portfolio_id, benchmark_portfolio_id, date, "
        "window_days, te, te_zero_vol) VALUES (%s, %s, %s, 250, 0.01, 0.01)",
        (fund_portfolio, bench["portfolio_id"], dt.date(2026, 1, 5)))

    result = removal.delete_benchmark(conn, bench["portfolio_id"])

    assert result["removed"]["fact_tracking_error"] == 1
    assert _rows_holding(conn, "portfolio_id", bench["portfolio_id"]) == {}
    # The fund's portfolio is not the benchmark's to remove.
    assert _count(conn, "SELECT COUNT(*) AS n FROM dim_portfolio WHERE portfolio_id = %s",
                  fund_portfolio) == 1


def test_a_benchmark_never_measured_reports_zero_tracking_error_rows(conn):
    bench = definitions.ensure_benchmark(conn, "TEST_NO_TE", "Never measured")
    result = removal.delete_benchmark(conn, bench["portfolio_id"])
    assert result["removed"]["fact_tracking_error"] == 0


# ---- The refusal, and the entity that is not the benchmark's own ---------------

def test_the_refusal_says_to_remove_the_holder_even_after_a_newer_version(conn):
    held = definitions.ensure_benchmark(conn, "TEST_HELD2", "Held")
    holder = definitions.ensure_benchmark(conn, "TEST_HOLDER2", "Holder")
    other = definitions.ensure_benchmark(conn, "TEST_OTHER2", "Other")
    definitions.add_version(
        conn, holder["portfolio_id"], effective_from=dt.date(2026, 1, 2),
        method="buy_and_hold", change_type="initial", reason="test",
        constituents=[{"label": "x", "series_id": held["series_id"], "weight": 100}])
    # A newer version without it does not release it: the first one stays.
    definitions.add_version(
        conn, holder["portfolio_id"], effective_from=dt.date(2026, 2, 2),
        method="buy_and_hold", change_type="rebalance", reason="test",
        constituents=[{"label": "y", "series_id": other["series_id"], "weight": 100}])

    with pytest.raises(removal.BenchmarkInUse, match="Remove that benchmark first"):
        removal.delete_benchmark(conn, held["portfolio_id"])
    assert definitions.benchmark_by_procode(conn, "TEST_HELD2") is not None


def test_an_adopted_entity_with_other_series_stays_whole(conn):
    entity = get_or_create_entity_id(conn, "TEST_ADOPTED", "index", name="A real index")
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO series_registry (entity_id, field, domain, source, frequency) "
        "VALUES (%s, 'PX_LAST', 'prices', 'bloomberg', 'daily')", (entity,))
    identifiers = _count(conn, "SELECT COUNT(*) AS n FROM dim_entity_identifiers WHERE entity_id = %s", entity)
    bench = definitions.ensure_benchmark(conn, "TEST_ADOPTED", "Adopts it")
    assert bench["entity_id"] == entity

    result = removal.delete_benchmark(conn, bench["portfolio_id"])

    assert result["removed"]["dim_entity"] == 0 and result["removed"]["series_registry"] == 1
    assert _count(conn, "SELECT COUNT(*) AS n FROM dim_entity WHERE entity_id = %s", entity) == 1
    assert _count(conn, "SELECT COUNT(*) AS n FROM dim_entity_identifiers WHERE entity_id = %s",
                  entity) == identifiers
    assert _count(conn, "SELECT COUNT(*) AS n FROM series_registry WHERE entity_id = %s", entity) == 1


# ---- A benchmark the contribution run has passed over ----------------------------

def _run_contribution(conn):
    """The contribution run's own statement, on the test connection: it
    writes a row per day for every portfolio with a valuation, benchmarks
    included."""
    from src.pipelines.analytics.contribution.run import _INSERT_SQL, METHOD

    conn.cursor().execute(
        _INSERT_SQL, {"start": dt.date(2026, 1, 1), "end": dt.date(2026, 1, 31), "method": METHOD})


def test_delete_takes_the_rows_the_contribution_run_wrote_for_it(conn):
    bench, _, _ = _two_versions(conn, "TEST_CONTRIBUTION")
    _run_contribution(conn)
    assert _count(conn, "SELECT COUNT(*) AS n FROM fact_contribution WHERE portfolio_id = %s",
                  bench["portfolio_id"]) == 2                    # one per day with a previous one

    result = removal.delete_benchmark(conn, bench["portfolio_id"])

    assert result["removed"]["fact_contribution"] == 2
    assert _rows_holding(conn, "portfolio_id", bench["portfolio_id"]) == {}


def test_delete_asks_the_catalog_which_tables_hold_the_portfolio(conn):
    """A table that references dim_portfolio and the removal has never
    heard of does not block it."""
    bench, _, _ = _two_versions(conn, "TEST_UNHEARD")
    cur = conn.cursor()
    cur.execute("CREATE TABLE test_unheard_of (portfolio_id INTEGER NOT NULL "
                "REFERENCES dim_portfolio (portfolio_id), note TEXT)")
    cur.execute("INSERT INTO test_unheard_of (portfolio_id, note) VALUES (%s, 'x')",
                (bench["portfolio_id"],))
    assert ("test_unheard_of", "portfolio_id") in removal.referencing_portfolio(conn)

    result = removal.delete_benchmark(conn, bench["portfolio_id"])

    assert result["removed"]["test_unheard_of"] == 1
    assert definitions.benchmark_by_procode(conn, "TEST_UNHEARD") is None


def test_a_removed_version_takes_the_contribution_of_the_valuation_that_goes(conn):
    from src.pipelines.analytics.benchmark.materialize import materialize

    bench, first, _ = _two_versions(conn, "TEST_VERSION_CONTRIBUTION")
    _run_contribution(conn)
    result = removal.delete_version(conn, bench["portfolio_id"], first)
    materialize(conn, bench["portfolio_id"])

    assert result["removed"]["fact_contribution"] == 2
    assert _count(conn, "SELECT COUNT(*) AS n FROM fact_contribution WHERE portfolio_id = %s",
                  bench["portfolio_id"]) == 0


# ---- Removing one version --------------------------------------------------------

def _two_versions(conn, procode):
    """A benchmark on one asset with three priced dates, a version from
    the first and another from the second, materialized."""
    from src.pipelines.analytics.benchmark.materialize import materialize

    asset = get_or_create_entity_id(conn, f"{procode}_ASSET", "security", name="Asset")
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO series_registry (entity_id, field, domain, source, frequency, status) "
        "VALUES (%s, 'PX_LAST', 'prices', 'test', 'daily', 'active') RETURNING series_id",
        (asset,))
    asset_series = cur.fetchone()["series_id"]
    for day, px in ((dt.date(2026, 1, 2), 10.0), (dt.date(2026, 1, 5), 11.0),
                    (dt.date(2026, 1, 6), 12.0)):
        cur.execute("INSERT INTO fact_prices (series_id, date, price, source) "
                    "VALUES (%s, %s, %s, 'test')", (asset_series, day, px))
    bench = definitions.ensure_benchmark(conn, procode, procode)
    basket = [{"label": "a", "series_id": asset_series, "weight": 1}]
    first = definitions.add_version(
        conn, bench["portfolio_id"], effective_from=dt.date(2026, 1, 2),
        method="buy_and_hold", change_type="initial", reason="test", constituents=basket)
    second = definitions.add_version(
        conn, bench["portfolio_id"], effective_from=dt.date(2026, 1, 5),
        method="buy_and_hold", change_type="rebalance", reason="test",
        supersedes_version_id=first, constituents=basket)
    materialize(conn, bench["portfolio_id"])
    return bench, first, second


def _level_dates(conn, bench):
    cur = conn.cursor()
    cur.execute("SELECT date FROM fact_prices WHERE series_id = %s ORDER BY date",
                (bench["series_id"],))
    return [r["date"] for r in cur.fetchall()]


def test_a_removed_version_leaves_no_row_and_the_rest_govern(conn):
    from src.pipelines.analytics.benchmark.materialize import materialize

    bench, first, second = _two_versions(conn, "TEST_VERSION_LATE")
    result = removal.delete_version(conn, bench["portfolio_id"], second)
    assert result["removed"]["dim_benchmark_version"] == 1
    assert result["removed"]["benchmark_constituent"] == 1
    assert result["removed"]["fact_prices"] == 3            # the levels go, to be rebuilt
    materialize(conn, bench["portfolio_id"])

    assert _rows_holding(conn, "version_id", second) == {}
    assert [v["version_id"] for v in definitions.versions(conn, bench["portfolio_id"])] == [first]
    # The first version holds the whole range again.
    assert _level_dates(conn, bench) == [dt.date(2026, 1, d) for d in (2, 5, 6)]
    assert _count(conn, "SELECT COUNT(DISTINCT date) AS n FROM fact_positions_model "
                        "WHERE portfolio_id = %s AND version_id = %s",
                  bench["portfolio_id"], first) == 3


def test_removing_the_first_version_moves_the_start_and_leaves_no_stale_level(conn):
    from src.pipelines.analytics.benchmark.materialize import materialize

    bench, first, second = _two_versions(conn, "TEST_VERSION_EARLY")
    removal.delete_version(conn, bench["portfolio_id"], first)
    summary = materialize(conn, bench["portfolio_id"])

    # The version that named it as superseded stays, without the mention.
    left = definitions.versions(conn, bench["portfolio_id"])
    assert [(v["version_id"], v["supersedes_version_id"]) for v in left] == [(second, None)]
    assert _rows_holding(conn, "version_id", first) == {}
    assert _level_dates(conn, bench) == [dt.date(2026, 1, 5), dt.date(2026, 1, 6)]
    assert summary["stale_levels"] == 0
    assert _count(conn, "SELECT COUNT(*) AS n FROM fact_portfolio_valuation "
                        "WHERE portfolio_id = %s", bench["portfolio_id"]) == 2


def _measured(conn, bench, days):
    """A fund with a stored tracking error against the benchmark on `days`."""
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO dim_portfolio (procode, source, display_name, portfolio_type, base_currency, status) "
        "VALUES (%s, 'fms', 'A fund', 'own_account', 'PEN', 'active') RETURNING portfolio_id",
        (f"{bench['procode']}_FUND",))
    fund = cur.fetchone()["portfolio_id"]
    for day in days:
        cur.execute(
            "INSERT INTO fact_tracking_error (portfolio_id, benchmark_portfolio_id, date, "
            "window_days, te, te_zero_vol) VALUES (%s, %s, %s, 250, 0.01, 0.01)",
            (fund, bench["portfolio_id"], day))
    return fund


def _measured_dates(conn, bench):
    cur = conn.cursor()
    cur.execute("SELECT date FROM fact_tracking_error WHERE benchmark_portfolio_id = %s ORDER BY date",
                (bench["portfolio_id"],))
    return [r["date"] for r in cur.fetchall()]


def test_a_removed_version_takes_the_tracking_error_computed_with_its_basket(conn):
    """The scheduled run only appends after the last stored date: rows left
    behind would never be computed again and the history would mix baskets."""
    days = [dt.date(2026, 1, d) for d in (2, 5, 6)]
    bench, first, second = _two_versions(conn, "TEST_VERSION_TE")
    other, _, _ = _two_versions(conn, "TEST_VERSION_TE_OTHER")
    _measured(conn, bench, days)
    _measured(conn, other, days)

    # The second version struck its holdings on the 5th: the 2nd was the
    # first version's and stays, for the history to be extended from.
    result = removal.delete_version(conn, bench["portfolio_id"], second)
    assert result["removed"]["fact_tracking_error"] == 2 and result["struck"] == days[1]
    assert _measured_dates(conn, bench) == days[:1]
    assert _measured_dates(conn, other) == days             # another benchmark's history


def test_removing_the_first_version_takes_the_whole_tracking_error_history(conn):
    days = [dt.date(2026, 1, d) for d in (2, 5, 6)]
    bench, first, _ = _two_versions(conn, "TEST_VERSION_TE_FIRST")
    _measured(conn, bench, days)
    assert removal.delete_version(conn, bench["portfolio_id"], first)["removed"]["fact_tracking_error"] == 3
    assert _measured_dates(conn, bench) == []


def test_a_version_of_a_benchmark_another_one_holds_is_refused(conn):
    """The removal rebuilds the levels; a benchmark built on them would keep
    the ones it computed from the old chain."""
    bench, first, second = _two_versions(conn, "TEST_VERSION_HELD")
    parent = definitions.ensure_benchmark(conn, "TEST_VERSION_PARENT", "Parent")
    definitions.add_version(
        conn, parent["portfolio_id"], effective_from=dt.date(2026, 1, 2),
        method="buy_and_hold", change_type="initial", reason="test",
        constituents=[{"label": "child", "series_id": bench["series_id"], "weight": 1}])

    with pytest.raises(removal.BenchmarkInUse, match="constituent of Parent"):
        removal.removable_version(conn, bench["portfolio_id"], second)
    with pytest.raises(removal.BenchmarkInUse):
        removal.delete_version(conn, bench["portfolio_id"], second)
    assert len(definitions.versions(conn, bench["portfolio_id"])) == 2
    # The parent's own versions are not held by anyone.
    definitions.add_version(
        conn, parent["portfolio_id"], effective_from=dt.date(2026, 1, 5),
        method="buy_and_hold", change_type="rebalance", reason="test",
        constituents=[{"label": "child", "series_id": bench["series_id"], "weight": 1}])
    assert removal.removable_version(conn, parent["portfolio_id"],
                                     definitions.versions(conn, parent["portfolio_id"])[-1]["version_id"])


def test_the_only_version_and_a_foreign_version_are_refused(conn):
    bench, first, second = _two_versions(conn, "TEST_VERSION_GUARD")
    other, other_first, _ = _two_versions(conn, "TEST_VERSION_OTHER")

    with pytest.raises(LookupError, match="not a version of"):
        removal.delete_version(conn, bench["portfolio_id"], other_first)
    with pytest.raises(LookupError):
        removal.delete_version(conn, 999_999, first)

    removal.delete_version(conn, bench["portfolio_id"], first)
    with pytest.raises(removal.LastVersion, match="remove the benchmark instead"):
        removal.delete_version(conn, bench["portfolio_id"], second)
    assert [v["version_id"] for v in definitions.versions(conn, bench["portfolio_id"])] == [second]
