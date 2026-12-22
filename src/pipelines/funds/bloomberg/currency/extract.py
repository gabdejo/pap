# src/pipelines/funds/bloomberg/currency/extract.py
# ---------------------------------------------------------------
# Pulls the look-through currency breakdown of funds with BQL, through
# Excel, and stages it in stg_funds_bloomberg_currency.
#
# Why Excel: BQL answers in BQNT and in the Excel add-in, but the
# Desktop API (//blp/bqlsvc) is not entitled here. So this drives a
# hidden Excel over COM (pywin32): one =BQL.Query() per fund side by
# side on a scratch sheet, wait for the cells, read the spills. No
# workbook is kept - the staging table is the record.
#
# The spill BQL returns, per fund:
#     ID      | sum(group(...))
#     USD     | 61.3            <- currency code, percentage points
#     GBp     | 3.9
#
# Things that vary per workstation and may need a nudge:
#   - QUERY: must be the exact string that works in the Excel cell.
#   - _load_addins: Excel started over COM loads no add-ins by itself.
#     If every fund comes back #NAME?, the Bloomberg add-in did not
#     load - that is the function to adjust.
#   - TIMEOUT_S: BQL holdings queries are slow on a cold terminal.
#
# pywin32 is imported inside fetch_blocks so the pure parts (and their
# tests) import on machines without it.
# ---------------------------------------------------------------

import logging
import time
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)

QUERY = "get(sum(group(weight(), by=crncy()))) for(holdings('{ticker}', dates={date}))"

STRIDE = 3          # columns per fund on the sheet: two of spill, one blank
MAX_ROWS = 200      # header + currencies; no fund holds 199 currencies
TIMEOUT_S = 300
POLL_S = 2

COLUMNS = ["parsekyable", "date", "crncy", "weight_pct"]
NO_CURRENCY = "N/A"


def extract_weights(parsekyables: list[str], as_of: date) -> pd.DataFrame:
    """[parsekyable, date, crncy, weight_pct] for the funds that answered."""
    blocks = fetch_blocks(parsekyables, as_of)
    rows, failed = [], []
    for ticker, values in blocks.items():
        try:
            rows += [(ticker, as_of, crncy, pct) for crncy, pct in parse_block(values)]
        except ValueError as exc:
            failed.append(ticker)
            logger.warning(f"{ticker} {as_of}: {exc}")
    if failed and len(failed) == len(blocks):
        raise RuntimeError(
            f"BQL returned no table for any of {len(blocks)} funds on {as_of}. "
            "If the cells say #NAME?, the Bloomberg add-in did not load (see _load_addins)."
        )
    logger.info(f"funds currency extract {as_of}: {len(blocks) - len(failed)} funds ok, "
                f"{len(failed)} failed.")
    return pd.DataFrame(rows, columns=COLUMNS)


def parse_block(values) -> list[tuple[str, float]]:
    """
    One fund's two-column spill (rows of (cell, cell), header included)
    -> [(crncy, weight_pct)]. Raises ValueError when the cells hold no
    BQL table (an error value, a timeout, an empty answer).
    """
    rows = [r for r in values if r[0] is not None or r[1] is not None]
    first = rows[0][0] if rows else None
    if not isinstance(first, str) or first.strip().upper() != "ID":
        raise ValueError(f"no BQL table (first cell: {first!r})")

    out = []
    for crncy, pct in rows[1:]:
        # COM hands Excel error cells over as huge negative ints.
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or pct != pct or abs(pct) > 1e6:
            continue
        code = crncy.strip() if isinstance(crncy, str) and crncy.strip() else NO_CURRENCY
        out.append((code, float(pct)))
    if not out:
        raise ValueError("BQL table has no numeric rows")
    return out


def fetch_blocks(parsekyables: list[str], as_of: date) -> dict:
    """{parsekyable: raw cell block} read from a scratch Excel sheet."""
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()        # scheduler jobs run on worker threads
    excel = win32com.client.DispatchEx("Excel.Application")
    try:
        excel.Visible = False
        excel.DisplayAlerts = False
        sheet = excel.Workbooks.Add().Worksheets(1)
        _load_addins(excel)

        for i, ticker in enumerate(parsekyables):
            formula = '=BQL.Query("' + QUERY.format(ticker=ticker, date=as_of.isoformat()) + '")'
            cell = sheet.Cells(1, 1 + i * STRIDE)
            try:
                cell.Formula2 = formula     # dynamic-array Excel: lets the result spill
            except Exception:
                cell.Formula = formula

        deadline = time.monotonic() + TIMEOUT_S
        time.sleep(POLL_S)
        while time.monotonic() < deadline:
            heads = [sheet.Cells(1, 1 + i * STRIDE).Value for i in range(len(parsekyables))]
            pending = sum(1 for v in heads if v is None or (isinstance(v, str) and "Requesting" in v))
            if not pending:
                break
            time.sleep(POLL_S)
        else:
            logger.warning(f"{pending} BQL cells still loading after {TIMEOUT_S}s; read as failed.")

        return {
            ticker: sheet.Range(sheet.Cells(1, 1 + i * STRIDE),
                                sheet.Cells(MAX_ROWS, 2 + i * STRIDE)).Value
            for i, ticker in enumerate(parsekyables)
        }
    finally:
        for book in list(excel.Workbooks):
            book.Close(SaveChanges=False)
        excel.Quit()
        pythoncom.CoUninitialize()


def _load_addins(excel) -> None:
    """Re-installs the add-ins of this Excel so an automation-started
    instance actually loads them, and connects Bloomberg's COM add-in."""
    for addin in excel.AddIns:
        if addin.Installed:
            addin.Installed = False
            addin.Installed = True
    for addin in excel.COMAddIns:
        if "bloomberg" in str(addin.Description).lower():
            addin.Connect = True


def load_stg_weights(conn, df: pd.DataFrame) -> int:
    """Appends rows not seen before; a weekly re-pull of an unchanged
    snapshot adds nothing. Returns the number of new rows."""
    inserted = 0
    for _, row in df.iterrows():
        cur = conn.execute(
            """
            INSERT INTO stg_funds_bloomberg_currency (parsekyable, date, crncy, weight_pct)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (parsekyable, date, crncy, weight_pct) DO NOTHING
            """,
            (row["parsekyable"], row["date"], row["crncy"], float(row["weight_pct"])),
        )
        inserted += cur.rowcount
    logger.info(f"stg_funds_bloomberg_currency: {inserted} new rows of {len(df)} pulled.")
    return inserted
