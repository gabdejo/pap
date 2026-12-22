# tests/funds/bloomberg/test_currency.py
# ---------------------------------------------------------------
# Pure parts of the fund currency pipeline: reading one fund's BQL
# spill as COM hands it over, and folding it into fact shape (minor
# units, percentage points, the no-currency bucket).
# ---------------------------------------------------------------

from datetime import date

import pandas as pd
import pytest

from src.pipelines.funds.bloomberg.currency.extract import COLUMNS, parse_block
from src.pipelines.funds.bloomberg.currency.run import last_month_end
from src.pipelines.funds.bloomberg.currency.transform import transform_weights

D = date(2026, 11, 30)
EXCEL_NA = -2146826246      # how COM returns a #N/A cell


def test_parse_block_reads_the_spill_and_stops_at_blanks():
    block = (
        ("ID", "sum(group(weight(),by=crncy()))"),
        ("USD", 61.5),
        ("GBp", 3.5),
        (None, 1.0),            # holdings BQL could not give a currency
        ("JPY", EXCEL_NA),      # error cell: skipped
        (None, None),
        (None, None),
    )
    assert parse_block(block) == [("USD", 61.5), ("GBp", 3.5), ("N/A", 1.0)]


@pytest.mark.parametrize("block", [
    ((None, None),),                                    # nothing came back
    (("#N/A Requesting Data...", None),),               # timed out
    ((EXCEL_NA, None),),                                # #N/A or #NAME?
    (("ID", "sum(...)"), (None, None)),                 # header only
])
def test_parse_block_refuses_what_is_not_a_table(block):
    with pytest.raises(ValueError):
        parse_block(block)


def test_transform_folds_minor_units_and_scales_to_fractions():
    raw = pd.DataFrame([
        ["F US Equity", D, "USD", 60.0],
        ["F US Equity", D, "GBP", 30.0],
        ["F US Equity", D, "GBp", 9.0],
        ["F US Equity", D, "N/A", 1.0],
        ["X US Equity", D, "USD", 100.0],               # outside the universe
    ], columns=COLUMNS)
    out = transform_weights(raw, {"F US Equity": 7})

    got = {(r.entity_id, r.date, r.currency): round(r.weight, 6) for r in out.itertuples()}
    assert got == {(7, D, "USD"): 0.60, (7, D, "GBP"): 0.39}
    assert set(out["source"]) == {"bloomberg"}


def test_last_month_end():
    assert last_month_end(date(2026, 12, 17)) == date(2026, 11, 30)
    assert last_month_end(date(2026, 1, 1)) == date(2025, 12, 31)
