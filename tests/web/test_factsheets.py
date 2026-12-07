# tests/web/test_factsheets.py
# ---------------------------------------------------------------
# Factsheets: the pure parts (periods, formats, rebasing, alpha), the
# catalog's own consistency, the template validation and the render's
# promise that one failing block never takes the sheet with it. The
# services the blocks call are replaced; no database.
# ---------------------------------------------------------------

import datetime as dt

import pytest

from web.api.services import factsheets as fs


def test_periods_start_at_the_prior_close_or_whole_months_back():
    control = dt.date(2026, 11, 26)
    assert fs.period_start("MTD", control) == dt.date(2026, 10, 31)
    assert fs.period_start("YTD", control) == dt.date(2025, 12, 31)
    assert fs.period_start("FY", control) == dt.date(2026, 10, 31)
    assert fs.period_start("FY", dt.date(2026, 10, 31)) == dt.date(2025, 10, 31)
    assert fs.period_start("3M", control) == dt.date(2026, 8, 26)
    assert fs.period_start("1Y", control) == dt.date(2025, 11, 26)
    with pytest.raises(fs.BlockError):
        fs.period_start("2W", control)
    for p in fs.PERIODS:
        assert fs.period_start(p, control) < control


def test_figures_are_formatted_as_the_tables_print_them():
    assert fs.fmt_return(0.00123, "bps") == "+12.3"
    assert fs.fmt_return(-0.00123, "bps", 0) == "-12"
    assert fs.fmt_return(0.1234, "pct") == "+12.34%"
    assert fs.fmt_return(None, "pct") == "-"
    assert fs.fmt_return(0.000001, "bps") == "0.0"
    assert fs.fmt_pct(0.1345) == "13.45%" and fs.fmt_pct(-0.0515, signed=True) == "-5.15%"
    assert fs.fmt_ratio(1.2) == "+1.20" and fs.fmt_sigma(-1.372) == "-1.37σ"
    assert fs.fmt_date("2026-11-26") == "26/11/2026"
    assert fs.tone(0.00123) == "pos" and fs.tone(-0.5, 1, 2) == "neg"
    assert fs.tone(0.000001) is None and fs.tone(None) is None


def test_lines_are_rebased_on_the_first_date_all_of_them_have():
    lines = [{"name": "A", "points": [["2026-01-02", 50.0], ["2026-01-05", 55.0], ["2026-01-06", 60.0]]},
             {"name": "B", "points": [["2026-01-05", 200.0], ["2026-01-06", 210.0]]},
             {"name": "empty", "points": []}]
    based = fs.rebase(lines)
    assert [s["name"] for s in based] == ["A", "B"]
    assert based[0]["points"] == [["2026-01-05", 100.0], ["2026-01-06", pytest.approx(60 / 55 * 100)]]
    assert based[1]["points"][0] == ["2026-01-05", 100.0]
    assert fs.rebase([]) == []


def test_cumulative_alpha_is_the_house_minus_each_line_in_basis_points():
    lines = [{"name": "HOUSE", "points": [["d1", 100.0], ["d2", 102.0]]},
             {"name": "OTHER", "points": [["d1", 10.0], ["d2", 10.1]]},
             {"name": "LATE", "points": [["d2", 5.0]]}]
    curves = fs.cumulative_alpha(lines[:2], "HOUSE")
    assert [c["name"] for c in curves] == ["OTHER"]
    assert curves[0]["points"][0] == ["d1", 0.0]
    assert curves[0]["points"][1][1] == pytest.approx(100.0)          # 2% - 1% = 100 bps
    # A line that starts later moves everyone's zero to its first date.
    assert fs.cumulative_alpha(lines, "HOUSE")[0]["points"] == [["d2", 0.0]]
    assert fs.cumulative_alpha(lines, "NOBODY") == []


def test_lines_are_labelled_by_short_names():
    assert [fs.short_afp(n) for n in ("HABITAT", "INTEGRA", "PRIMA", "PROFUTURO", "PROFUTURO F3")] == [
        "HAB", "INT", "PRI", "PRO", "PRO"]
    assert fs.short_benchmark(3) == "BMK3" and fs.short_benchmark(None) == "BMK"
    lines = [{"name": "HABITAT"}, {"name": "Index A", "benchmark": True}, {"name": "PROFUTURO"}]
    assert fs.short_names(lines, 2) == {"HABITAT": "HAB", "Index A": "BMK2", "PROFUTURO": "PRO"}
    # Two benchmarks of one fund in the same chart are told apart.
    two = fs.short_names(lines + [{"name": "Index B", "benchmark": True}], 2)
    assert (two["Index A"], two["Index B"]) == ("BMK2a", "BMK2b")


def test_the_catalog_is_consistent_and_covers_unit_value_and_benchmarks():
    blocks = fs.catalog()
    assert {b["module"] for b in blocks} == {"SPP Unit Value", "Benchmarks", "Text"}
    assert len({b["key"] for b in blocks}) == len(blocks)
    for b in blocks:
        assert "fn" not in b and b["title"] and b["description"]
        assert b["kind"] in ("table", "chart", "stats", "text", "heading")
        for p in b["params"]:
            assert p["type"] in ("period", "window", "months", "benchmark", "against", "text")
            assert {"key", "label", "default"} <= set(p)


def test_a_template_keeps_only_what_its_blocks_take():
    t = fs.validate_template({
        "name": "  Fund 2 monthly ", "team": " Equities ", "fund": 2,
        "blocks": [{"key": "bench.rolling_te", "title": " TE ",
                    "params": {"window": 40, "period": "1Y", "junk": 1, "benchmark": ""}},
                   {"key": "text.note", "params": {"text": "Our view."}}]})
    assert (t["name"], t["team"], t["fund"]) == ("Fund 2 monthly", "Equities", 2)
    assert t["blocks"][0] == {"key": "bench.rolling_te", "title": "TE",
                              "params": {"window": 40, "period": "1Y"},
                              "width": "full", "height": "normal"}
    assert t["blocks"][1]["params"] == {"text": "Our view."}
    assert t["settings"] == {"orientation": "portrait"}


def test_a_template_keeps_the_layout_of_each_block_and_of_the_sheet():
    t = fs.validate_template({
        "name": "A", "settings": {"orientation": "landscape", "junk": 1},
        "blocks": [{"key": "bench.rolling_alpha", "width": "two_thirds", "height": "tall"},
                   {"key": "text.note", "width": "third", "params": {"text": "x"}},
                   {"key": "text.heading", "width": "half"}]})
    assert [(b["width"], b["height"]) for b in t["blocks"]] == [
        ("two_thirds", "tall"), ("third", "normal"), ("full", "normal")]   # a heading spans the sheet
    assert t["settings"] == {"orientation": "landscape"}


def test_blocks_share_a_row_while_their_widths_fit_six_columns():
    def b(key, width, kind="chart"):
        return {"key": key, "width": width, "kind": kind}

    rows = fs.rows_of([b("a", "half"), b("b", "half"), b("c", "two_thirds"), b("d", "half"),
                       b("e", "third"), b("h", "third", "heading"), b("f", "third"),
                       b("g", "third"), b("i", "third"), b("j", "nonsense")])
    assert [[x["key"] for x in r] for r in rows] == [
        ["a", "b"], ["c"], ["d", "e"], ["h"], ["f", "g", "i"], ["j"]]
    assert fs.rows_of([]) == []


@pytest.mark.parametrize("payload, message", [
    ({"name": " "}, "needs a name"),
    ({"name": "x" * 121}, "too long"),
    ({"name": "A", "fund": "2"}, "fund type"),
    ({"name": "A", "blocks": [{"key": "nope"}]}, "not in the catalog"),
    ({"name": "A", "blocks": [{"key": "text.note", "params": {"text": ["a"]}}]}, "plain value"),
    ({"name": "A", "blocks": [{"key": "text.note", "params": {"text": "x" * 4001}}]}, "too long"),
    ({"name": "A", "blocks": [{"key": "text.heading"}] * 41}, "at most"),
    ({"name": "A", "blocks": [{"key": "text.note", "width": "quarter"}]}, "not a width"),
    ({"name": "A", "blocks": [{"key": "spp.rank", "height": "huge"}]}, "not a height"),
    ({"name": "A", "settings": {"orientation": "diagonal"}}, "orientation"),
])
def test_a_bad_template_is_refused_naming_the_problem(payload, message):
    with pytest.raises(ValueError, match=message):
        fs.validate_template(payload)


WINDOWS = {
    "control": "2026-11-26",
    "return_columns": [["d0", "26/11", "bps"], ["ytd", "YTD", "pct"], ["level", "Unit value", "level"]],
    "absolute": [
        {"afp": "OTHER", "fund": 2, "values": {"d0": -0.0002, "ytd": 0.05}},
        {"afp": "HOUSE", "fund": 2, "values": {"d0": 0.0012, "ytd": 0.061}},
        {"afp": "Index", "fund": 2, "benchmark": True, "values": {"d0": None, "ytd": 0.04}},
        {"afp": "HOUSE", "fund": 3, "values": {"d0": 0.5, "ytd": 0.5}},
    ],
    "relative": [],
}


@pytest.fixture
def no_database(monkeypatch):
    monkeypatch.setattr(fs.spp, "house", lambda: "HOUSE")
    monkeypatch.setattr(fs.spp, "windows", lambda day, metric: WINDOWS)
    monkeypatch.setattr(fs.benchmarks, "list_benchmarks", lambda: [])


def test_the_render_formats_a_table_and_survives_the_blocks_that_fail(no_database):
    out = fs.render({"fund": 2, "blocks": [
        {"key": "spp.returns_absolute", "title": "Returns", "width": "half", "height": "tall"},
        {"key": "bench.windows"},                      # no benchmark for the fund
        {"key": "gone.block"},                         # not in the catalog
        {"key": "text.note", "params": {"text": ""}},  # nothing written
        {"key": "text.heading", "params": {"text": "Risk"}},
    ]})
    assert (out["fund"], out["control"], out["house"]) == (2, "2026-11-26", "HOUSE")
    table, missing, gone, empty, heading = out["blocks"]

    assert table["kind"] == "table" and table["title"] == "Returns"
    assert (table["width"], table["height"]) == ("half", "tall")
    assert (missing["width"], missing["height"]) == ("full", "normal")
    assert [c["label"] for c in table["columns"]] == ["", "26/11", "YTD"]     # no level column
    assert [r["cells"][0] for r in table["rows"]] == ["HOUSE", "OTHER", "Index"]
    assert table["rows"][0] == {"cells": ["HOUSE", "+12.0", "+6.10%"],
                                "tones": [None, "pos", "pos"], "bold": True}
    assert table["rows"][1]["cells"][1] == "-2.0" and table["rows"][1]["tones"][1] == "neg"
    assert table["rows"][2]["cells"][1] == "-"

    assert missing["kind"] == "error" and "No benchmark" in missing["error"]
    assert missing["title"] == "Benchmark performance windows"
    assert gone["kind"] == "error" and "not in the catalog" in gone["error"]
    assert empty["kind"] == "error"
    assert heading == {"key": "text.heading", "title": "Section heading", "kind": "heading",
                       "text": "Risk", "width": "full", "height": "normal"}


def test_a_period_starts_at_the_close_the_return_tables_use_as_base(no_database, monkeypatch):
    # 31/10/2026 is a Saturday: the fiscal year's base is the close of 30/10.
    monkeypatch.setattr(fs.spp, "windows", lambda day, metric: {
        **WINDOWS, "dates": {"fy": "2026-10-30", "year": "2025-12-31", "m3": None}})
    ctx = fs.Context(2)
    assert ctx.span({"period": "FY"})[0] == dt.date(2026, 10, 30)
    assert ctx.span({})[::2] == (dt.date(2025, 12, 31), "YTD")
    assert ctx.span({"period": "3M"})[0] == dt.date(2026, 8, 26)       # no base: whole months back
    assert ctx.span({"period": "1M"})[:2] == (dt.date(2026, 10, 26), dt.date(2026, 11, 26))


def test_an_unexpected_failure_in_one_block_is_contained(no_database, monkeypatch):
    def boom(day, months, metric):
        raise RuntimeError("database went away")

    monkeypatch.setattr(fs.spp, "positions", boom)
    out = fs.render({"fund": 2, "blocks": [{"key": "spp.rank"}, {"key": "spp.returns_absolute"}]})
    assert out["blocks"][0]["kind"] == "error" and "database went away" in out["blocks"][0]["error"]
    assert out["blocks"][1]["kind"] == "table"


def test_a_sheet_without_a_fund_is_refused():
    with pytest.raises(ValueError, match="fund"):
        fs.render({"blocks": []})
