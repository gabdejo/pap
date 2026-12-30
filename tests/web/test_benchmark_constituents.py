# tests/web/test_benchmark_constituents.py
# ---------------------------------------------------------------
# The constituents read of the Benchmarks panel: how a series covers
# the index's dates (quote_gaps) and its line on the index's scale
# (rebased_line). Both are pure - no database.
# ---------------------------------------------------------------

import datetime as dt

from web.api.services.benchmarks import LONG_GAP_DAYS, quote_gaps, rebased_line


def d(day, month=3):
    return dt.date(2026, month, day)


# Monday 2 March to Friday 13 March 2026, weekdays.
GRID = [d(2), d(3), d(4), d(5), d(6), d(9), d(10), d(11), d(12), d(13)]


# ---- quote_gaps -----------------------------------------------------------------

def test_a_series_that_quotes_on_every_index_date_carries_nothing():
    g = quote_gaps(GRID, GRID)
    assert (g["quotes"], g["dates"], g["carried"]) == (10, 10, 0)
    assert g["last"] == d(13) and g["behind_days"] == 0
    # The weekend is the longest stretch, and not a long one.
    assert g["longest"] == {"from": d(6), "to": d(9), "days": 3, "open": False}
    assert g["long_gaps"] == []


def test_a_hole_inside_the_window_is_counted_and_called_out():
    quotes = [d(2), d(3), d(11), d(12), d(13)]            # nothing from the 4th to the 10th
    g = quote_gaps(quotes, GRID)
    assert g["quotes"] == 5 and g["carried"] == 5
    assert g["longest"] == {"from": d(3), "to": d(11), "days": 8, "open": False}
    assert g["long_gaps"] == [g["longest"]]


def test_a_series_that_stopped_quoting_is_behind_and_the_stretch_is_open():
    quotes = [d(2), d(3), d(4)]
    g = quote_gaps(quotes, GRID)
    assert g["last"] == d(4) and g["behind_days"] == 9
    assert g["carried"] == 7
    assert g["longest"] == {"from": d(4), "to": d(13), "days": 9, "open": True}
    assert g["long_gaps"] == [g["longest"]]


def test_a_stretch_that_began_before_the_window_reaches_into_it():
    quotes = [dt.date(2026, 2, 20), d(5), d(6), d(9), d(10), d(11), d(12), d(13)]
    g = quote_gaps(quotes, GRID)
    assert g["quotes"] == 7 and g["carried"] == 3
    assert g["longest"] == {"from": dt.date(2026, 2, 20), "to": d(5), "days": 13, "open": False}


def test_a_stretch_before_a_window_that_opens_on_a_quote_is_not_the_windows():
    quotes = [dt.date(2026, 1, 5)] + GRID
    g = quote_gaps(quotes, GRID)
    assert g["longest"]["days"] == 3 and g["long_gaps"] == []


def test_the_threshold_is_more_than_five_days():
    # Wednesday to Monday over a two-day holiday and a weekend: 5 days.
    quotes = [d(2), d(3), d(4), d(9), d(10), d(11), d(12), d(13)]
    assert LONG_GAP_DAYS == 5
    assert quote_gaps(quotes, GRID)["long_gaps"] == []
    assert len(quote_gaps([d(2), d(3), d(9), d(10), d(11), d(12), d(13)], GRID)["long_gaps"]) == 1


def test_a_series_without_a_quote_in_reach_is_all_carried():
    g = quote_gaps([], GRID)
    assert (g["quotes"], g["carried"], g["last"], g["behind_days"], g["longest"]) == (0, 10, None, None, None)


# ---- rebased_line ---------------------------------------------------------------

INDEX = {day: 100.0 + i for i, day in enumerate(GRID)}     # 100 on the 2nd ... 109 on the 13th


def test_the_line_starts_on_the_index_and_follows_its_own_price():
    prices = {d(2): 50.0, d(3): 55.0, d(13): 60.0}
    line = rebased_line(prices, {}, GRID, INDEX)
    assert [day for day, _ in line] == [d(2), d(3), d(13)]           # its own quotes only
    assert [round(v, 6) for _, v in line] == [100.0, 110.0, 120.0]


def test_the_base_is_the_quote_the_index_used_on_the_first_date():
    # Last quoted in February: that is the price behind the window's first level.
    prices = {dt.date(2026, 2, 27): 40.0, d(4): 44.0}
    line = rebased_line(prices, {}, GRID, INDEX)
    assert line == [(d(4), 44.0 / 40.0 * 100.0)]


def test_a_series_born_inside_the_window_starts_at_the_index_value_of_that_day():
    prices = {d(5): 10.0, d(6): 11.0}
    line = rebased_line(prices, {}, GRID, INDEX)
    assert line[0] == (d(5), INDEX[d(5)])
    assert round(line[1][1], 6) == round(INDEX[d(5)] * 1.1, 6)


def test_a_dividend_is_reinvested_as_the_materialization_does():
    # 2% dividend ex on the 4th: the price drops 2% and the line does not.
    prices = {d(2): 100.0, d(3): 100.0, d(4): 98.0, d(5): 98.0}
    line = rebased_line(prices, {d(4): 0.98}, GRID, INDEX)
    assert [round(v, 6) for _, v in line] == [100.0, 100.0, 100.0, 100.0]


def test_no_prices_no_line():
    assert rebased_line({}, {}, GRID, INDEX) == []
    assert rebased_line({dt.date(2027, 1, 4): 5.0}, {}, GRID, INDEX) == []
