# web/api/services/factsheets.py
# ---------------------------------------------------------------------------
# Factsheets: sheets a team composes from the platform's own tables, charts
# and figures. For now the catalog covers two modules: SPP Unit Value and
# Benchmarks.
#
# Three parts:
#
#   The catalog   every block a sheet can hold, declared with @block: its
#                 key, the module it comes from, what it shows and the
#                 parameters it takes. A block is a FUNCTION that calls the
#                 same service the screen calls (spp.windows,
#                 benchmarks.rolling_alpha...), so a sheet cannot print a
#                 figure the screen would not.
#
#   The render    render(sheet) runs each block at one control date and one
#                 fund type and returns it in a few plain shapes - table,
#                 chart, stats, text, heading - already formatted. The
#                 preview on screen and the PDF both draw those shapes and
#                 nothing else, which keeps them identical and lets a new
#                 block appear in both without touching either.
#
#   The templates what a team saved: name, team, fund, the sheet's settings
#                 and the ordered list of {key, title, params, width,
#                 height}. Never the figures.
#
# The sheet is a grid of six columns: a block takes a third, a half, two
# thirds or the whole width, and consecutive blocks share a row while they
# fit - two charts side by side, a chart next to its commentary. A chart
# also has a height. Layout travels with the block and is the same on
# screen and on paper.
#
# A block that fails (no benchmark for the fund, no data in the window)
# renders as a block that says why; the rest of the sheet still prints.
# ---------------------------------------------------------------------------

from __future__ import annotations

import datetime as dt
import logging
import re

import pandas as pd
from psycopg.types.json import Jsonb

from src.db.connection import get_connection
from src.pipelines.prices.sbs.valor_cuota import afps
from web.api.services import benchmarks, spp

logger = logging.getLogger(__name__)

PERIODS = ("MTD", "YTD", "FY", "1M", "3M", "6M", "1Y", "3Y", "5Y")
# The reference date of the return tables each period starts at, where
# there is one: the CLOSE the tables use as base (30/10 when 31/10 was a
# Saturday), so a chart starts on the same day as its column.
_PERIOD_BASE = {"MTD": "month", "YTD": "year", "FY": "fy", "3M": "m3", "6M": "m6",
                "1Y": "m12", "3Y": "a3", "5Y": "a5"}
_MONTHS_BACK = {"1M": 1, "3M": 3, "6M": 6, "1Y": 12, "3Y": 36, "5Y": 60}
MAX_BLOCKS = 40
MAX_TEXT = 4000
# Columns of the sheet's six-column grid each width takes.
WIDTHS = {"third": 2, "half": 3, "two_thirds": 4, "full": 6}
HEIGHTS = ("short", "normal", "tall")
ORIENTATIONS = ("portrait", "landscape")


def layout_of(item: dict, kind: str | None = None) -> dict:
    """The width and height a block is drawn with: what was asked when it
    is one of the known ones, else the whole width and the normal height.
    A heading always spans the sheet. PURE."""
    width = item.get("width") if item.get("width") in WIDTHS else "full"
    height = item.get("height") if item.get("height") in HEIGHTS else "normal"
    return {"width": "full" if kind == "heading" else width, "height": height}


def rows_of(blocks: list[dict]) -> list[list[dict]]:
    """
    The blocks arranged in the rows they print in: consecutive blocks
    share a row while their widths fit the six columns; a heading takes a
    row of its own. PURE - the screen and the PDF follow the same rule
    (CSS grid and pdf.js), and this is its statement in one place.
    """
    rows, used = [], 0
    for b in blocks:
        span = WIDTHS[layout_of(b, b.get("kind"))["width"]]
        if not rows or used + span > 6:
            rows.append([])
            used = 0
        rows[-1].append(b)
        used += span
    return rows


class BlockError(ValueError):
    """A block cannot be drawn as asked; the message is shown in its place."""


# ---- Pure helpers ------------------------------------------------------------

def period_start(period: str, control: dt.date) -> dt.date:
    """
    The date a period is read from, counting back from the control date.
    MTD, YTD and FY start at the last day of the prior period (the close
    the return tables use as base); the rest go back whole months.
    """
    if period == "MTD":
        return control.replace(day=1) - dt.timedelta(days=1)
    if period == "YTD":
        return dt.date(control.year - 1, 12, 31)
    if period == "FY":
        return spp.fiscal_year_start(control) - dt.timedelta(days=1)
    if period in _MONTHS_BACK:
        return spp._months_back(control, _MONTHS_BACK[period])
    raise BlockError(f"Unknown period '{period}'.")


def fmt_return(v, unit: str, digits: int = 1) -> str:
    """A return as the tables print it: basis points without suffix,
    percent with two decimals, both signed."""
    if v is None or pd.isna(v):
        return "-"
    x = round(v * 100, 2) if unit == "pct" else round(v * 10000, digits)
    sign = "+" if x > 0 else ("-" if x < 0 else "")
    return f"{sign}{abs(x):,.{2 if unit == 'pct' else digits}f}" + ("%" if unit == "pct" else "")


def fmt_pct(v, signed: bool = False) -> str:
    if v is None or pd.isna(v):
        return "-"
    x = round(v * 100, 2)
    sign = ("+" if x > 0 else "-" if x < 0 else "") if signed else ("-" if x < 0 else "")
    return f"{sign}{abs(x):,.2f}%"


def fmt_ratio(v) -> str:
    if v is None or pd.isna(v):
        return "-"
    x = round(v, 2)
    return f"{'+' if x > 0 else '-' if x < 0 else ''}{abs(x):,.2f}"


def fmt_sigma(z) -> str:
    return "-" if z is None else f"{'+' if z > 0 else '-' if z < 0 else ''}{abs(z):,.2f}σ"


def fmt_date(d) -> str:
    return pd.Timestamp(str(d)).date().strftime("%d/%m/%Y")


def tone(v, scale: float = 10000, digits: int = 1):
    """'pos' / 'neg' / None for a figure, judged on what is printed: a
    return that rounds to zero carries no color."""
    if v is None or pd.isna(v):
        return None
    x = round(v * scale, digits)
    return "pos" if x > 0 else ("neg" if x < 0 else None)


def short_afp(name) -> str:
    """An AFP in a label at the end of a line: its first three letters
    (HAB, INT, PRI, PRO); 'PROFUTURO F3' is PRO too."""
    return re.sub(r" F\d$", "", str(name or ""))[:3].upper()


def short_benchmark(fund, index: int = 0, count: int = 1) -> str:
    """A benchmark in a label: BMK plus the fund type it is assigned to
    (BMK3); several of one fund in a chart take a letter (BMK3a, BMK3b)."""
    return f"BMK{'' if fund is None else fund}" + (chr(97 + index) if count > 1 else "")


def short_names(lines: list[dict], fund) -> dict:
    """{name: short name} of the lines of one chart. `lines`: dicts with
    'name' and a truthy 'benchmark' on the benchmarks. PURE."""
    benchmarks = [s["name"] for s in lines if s.get("benchmark")]
    return {s["name"]: (short_benchmark(fund, benchmarks.index(s["name"]), len(benchmarks))
                        if s.get("benchmark") else short_afp(s["name"])) for s in lines}


def rebase(lines: list[dict]) -> list[dict]:
    """
    Level series rebased to 100 on the first date EVERY one has, so all
    lines leave the same point. `lines`: [{"name", "points": [[date, v]]}];
    series without points are dropped. PURE.
    """
    lines = [s for s in lines if s.get("points")]
    if not lines:
        return []
    start = max(s["points"][0][0] for s in lines)
    out = []
    for s in lines:
        pts = [p for p in s["points"] if p[0] >= start]
        if not pts or not pts[0][1]:
            continue
        out.append({**s, "points": [[d, v / pts[0][1] * 100.0] for d, v in pts]})
    return out


def cumulative_alpha(lines: list[dict], house: str) -> list[dict]:
    """
    The house's cumulative return minus each other line's, in basis points,
    from the first date every series has and on the dates the house quotes
    (the Panel's alphaOf). PURE.
    """
    based = rebase(lines)
    own = next((s for s in based if s["name"] == house), None)
    if own is None:
        return []
    mine = dict(own["points"])
    out = []
    for s in based:
        if s["name"] == house:
            continue
        pts = [[d, (mine[d] - v) * 100.0] for d, v in s["points"] if d in mine]
        if pts:
            out.append({**s, "points": pts})
    return out


# Days a benchmark may start after the funds and still be drawn with them.
BENCH_LATE_DAYS = 7


def covering_benchmarks(lines: list[dict], house: str) -> tuple[list[dict], list[str]]:
    """
    The lines a comparison over a whole period can draw, and the names of
    the benchmarks left out of it. Every line is rebased on the first date
    all of them have, so an index whose history starts well into the period
    would cut the AFPs' to its own: it is left out instead. A benchmark
    keeps only the dates the house quotes. PURE.
    """
    funds = [s for s in lines if not s.get("benchmark") and s["points"]]
    mine = {p[0] for s in funds if s["name"] == house for p in s["points"]}
    if not mine:
        return funds, []
    start = pd.Timestamp(max(s["points"][0][0] for s in funds))
    kept, left_out = [], []
    for s in (s for s in lines if s.get("benchmark")):
        pts = [p for p in s["points"] if p[0] in mine]
        if pts and (pd.Timestamp(pts[0][0]) - start).days <= BENCH_LATE_DAYS:
            kept.append({**s, "points": pts})
        else:
            left_out.append(s["name"])
    return funds + kept, left_out


# ---- The catalog -------------------------------------------------------------

CATALOG: dict[str, dict] = {}


def block(key: str, module: str, kind: str, title: str, description: str, params=()):
    """Registers a block of the catalog. `params`: the inputs the editor
    offers, each {"key", "label", "type", "default"}; `type` is one of
    period, window, months, benchmark, against, text."""
    def register(fn):
        CATALOG[key] = {"key": key, "module": module, "kind": kind, "title": title,
                        "description": description, "params": list(params), "fn": fn}
        return fn
    return register


P_PERIOD = {"key": "period", "label": "Period", "type": "period", "default": "YTD"}
P_BENCH = {"key": "benchmark", "label": "Benchmark", "type": "benchmark", "default": ""}
P_WINDOW = {"key": "window", "label": "Window (days)", "type": "window",
            "default": benchmarks.ROLLING_WINDOW_DEFAULT}
P_AGAINST = {"key": "against", "label": "Against", "type": "against",
             "default": benchmarks.AGAINST_BENCHMARK}
P_TEXT = {"key": "text", "label": "Text", "type": "text", "default": ""}


def catalog() -> list[dict]:
    """The catalog as the editor reads it, in declaration order."""
    return [{k: v for k, v in b.items() if k != "fn"} for b in CATALOG.values()]


# ---- Context of one render ---------------------------------------------------

class Context:
    """What every block of a sheet shares: the fund type, the control date
    (snapped to the unit value book's last close on or before it) and the
    reads several blocks would otherwise repeat."""

    def __init__(self, fund: int, day=None):
        self.fund = int(fund)
        self.day = day
        self._windows = None
        self._control = None
        self._list = None

    @property
    def house(self) -> str:
        return spp.house()

    def windows(self) -> dict:
        if self._windows is None:
            self._windows = spp.windows(self.day, "valor_cuota")
        return self._windows

    @property
    def control(self) -> dt.date:
        if self._control is None:
            control = self.windows().get("control")
            if not control:
                raise BlockError("The unit value book has no data on or before the control date.")
            self._control = pd.Timestamp(control).date()
        return self._control

    def benchmark(self, params: dict) -> dict:
        """The benchmark a block asks for; without one, the first index
        assigned to the sheet's fund."""
        if self._list is None:
            self._list = benchmarks.list_benchmarks()
        asked = str(params.get("benchmark") or "").strip()
        if asked:
            found = next((b for b in self._list if b["procode"] == asked), None)
            if found is None:
                raise BlockError(f"Benchmark '{asked}' does not exist any more.")
            return found
        found = next((b for b in self._list if b.get("fund") == self.fund and b.get("points")), None)
        if found is None:
            raise BlockError(f"No benchmark with computed levels is assigned to Fund {self.fund}.")
        return found

    def span(self, params: dict) -> tuple[dt.date, dt.date, str]:
        period = params.get("period") or "YTD"
        start = period_start(period, self.control)
        base = (self.windows().get("dates") or {}).get(_PERIOD_BASE.get(period))
        if base:
            start = pd.Timestamp(base).date()
        return start, self.control, period


def _window(params: dict) -> int:
    try:
        n = int(params.get("window") or benchmarks.ROLLING_WINDOW_DEFAULT)
    except (TypeError, ValueError):
        raise BlockError("The window is a whole number of days.") from None
    if not benchmarks.ROLLING_WINDOW_MIN <= n <= benchmarks.ROLLING_WINDOW_MAX:
        raise BlockError(f"The window goes from {benchmarks.ROLLING_WINDOW_MIN} "
                         f"to {benchmarks.ROLLING_WINDOW_MAX} days.")
    return n


def _line(name: str, points: list, house: bool = False, **more) -> dict:
    return {"name": name, "type": "line", "house": house,
            "x": [p[0] for p in points], "y": [p[1] for p in points], **more}


def _house_first(rows: list[dict], house: str) -> list[dict]:
    """The house, then the other AFPs, then the benchmarks; each group in
    the order it came."""
    return sorted(rows, key=lambda r: 2 if r.get("benchmark") else (0 if r["afp"] == house else 1))


# ---- SPP unit value ----------------------------------------------------------

def _returns_table(ctx: Context, rows: list[dict], label_of) -> dict:
    w = ctx.windows()
    cols = [c for c in w["return_columns"] if c[2] != "level"]
    rows = _house_first([r for r in rows if r["fund"] == ctx.fund], ctx.house)
    if not rows:
        raise BlockError(f"No unit value series for Fund {ctx.fund}.")
    return {
        "kind": "table",
        "columns": [{"label": "", "align": "left"}] + [{"label": c[1]} for c in cols],
        "rows": [{"cells": [label_of(r)] + [fmt_return(r["values"].get(c[0]), c[2]) for c in cols],
                  "tones": [None] + [tone(r["values"].get(c[0]), 100 if c[2] == "pct" else 10000,
                                          2 if c[2] == "pct" else 1) for c in cols],
                  "bold": r["afp"] == ctx.house} for r in rows],
        "note": "Newest on the left. Up to 6M in basis points; from YTD on in percent; "
                "3Y, 5Y and 10Y annualized. The daily columns are that day's move.",
    }


@block("spp.returns_absolute", "SPP Unit Value", "table", "Returns by AFP",
       "The return of every AFP's fund (and of the benchmarks assigned to it) over the "
       "standard windows, at the control date.")
def spp_returns_absolute(ctx: Context, params: dict) -> dict:
    out = _returns_table(ctx, ctx.windows()["absolute"], lambda r: r["afp"])
    out["subtitle"] = f"Fund {ctx.fund} · absolute returns"
    return out


@block("spp.returns_relative", "SPP Unit Value", "table", "Relative returns",
       "The house fund's return and its difference against each competitor and each "
       "assigned benchmark, over the standard windows.")
def spp_returns_relative(ctx: Context, params: dict) -> dict:
    out = _returns_table(
        ctx, ctx.windows()["relative"],
        lambda r: r["afp"] if r.get("absolute") else f"vs {r['afp']}")
    out["subtitle"] = f"Fund {ctx.fund} · {ctx.house} (absolute) and {ctx.house} minus each one"
    return out


def _fund_lines(ctx: Context, params: dict) -> tuple[list[dict], dt.date, str, str]:
    """The AFPs' unit values and the benchmarks that cover the period, its
    end and name, and the sentence for the note on the ones left out."""
    start, end, period = ctx.span(params)
    # spp.series leaves the benchmarks out unless asked.
    data = spp.series(ctx.fund, None, "valor_cuota", start, end, benchmarks=True)
    lines = [{"name": s["afp"], "points": s["points"], "benchmark": bool(s.get("benchmark"))}
             for s in data["series"]]
    lines, left_out = covering_benchmarks(lines, ctx.house)
    missing = (f" Not drawn, without levels from the start of the period: {', '.join(left_out)}."
               if left_out else "")
    return lines, end, period, missing


@block("spp.unit_value_chart", "SPP Unit Value", "chart", "Unit value, base 100",
       "The unit value of every AFP's fund and of the assigned benchmarks, rebased to 100 "
       "at the start of the period.", params=[P_PERIOD])
def spp_unit_value_chart(ctx: Context, params: dict) -> dict:
    lines, end, period, missing = _fund_lines(ctx, params)
    based = rebase(lines)
    if not based:
        raise BlockError("No unit values in the period.")
    short = short_names(based, ctx.fund)
    return {"kind": "chart",
            "subtitle": f"Fund {ctx.fund} · {period} · {fmt_date(based[0]['points'][0][0])} to {fmt_date(end)}",
            "traces": [_line(s["name"], s["points"], s["name"] == ctx.house, short=short[s["name"]],
                             benchmark=s["benchmark"], dash="dot" if s["benchmark"] else None)
                       for s in based],
            "y_title": "Base 100", "note": "Every line starts at 100 on the first date all of them have." + missing}


@block("spp.alpha_chart", "SPP Unit Value", "chart", "Cumulative alpha",
       "The house fund's cumulative return minus each competitor's and each assigned "
       "benchmark's, in basis points, over the period.", params=[P_PERIOD])
def spp_alpha_chart(ctx: Context, params: dict) -> dict:
    lines, end, period, missing = _fund_lines(ctx, params)
    curves = cumulative_alpha(lines, ctx.house)
    if not curves:
        raise BlockError("Not enough data in the period for an alpha.")
    short = short_names(curves, ctx.fund)
    return {"kind": "chart",
            "subtitle": f"{ctx.house} F{ctx.fund} minus each one · {period} · "
                        f"{fmt_date(curves[0]['points'][0][0])} to {fmt_date(end)}",
            "traces": [_line(s["name"], s["points"], short=short[s["name"]], benchmark=s["benchmark"],
                             dash="dot" if s["benchmark"] else None) for s in curves],
            "y_title": "Cumulative alpha (bps)", "y_suffix": " bps", "zero": True,
            "note": "Above zero the house is ahead of that line since the start of the period." + missing}


@block("spp.rank", "SPP Unit Value", "table", "Monthly rank",
       "The place of every AFP's fund among its competitors by monthly return, month by "
       "month, with the month to date first.",
       params=[{"key": "months", "label": "Months", "type": "months", "default": 12}])
def spp_rank(ctx: Context, params: dict) -> dict:
    try:
        months = max(1, min(36, int(params.get("months") or 12)))
    except (TypeError, ValueError):
        raise BlockError("Months is a whole number.") from None
    pos = spp.positions(ctx.day, months, "valor_cuota")
    rows = _house_first([r for r in pos["rows"] if r["fund"] == ctx.fund], ctx.house)
    if not rows:
        raise BlockError(f"Not enough closed months to rank Fund {ctx.fund}.")
    periods = pos["periods"][::-1]
    return {
        "kind": "table",
        "subtitle": f"Fund {ctx.fund} · 1 is the best return of the month among {len(rows)}",
        "columns": [{"label": "", "align": "left"}] + [{"label": p["label"]} for p in periods],
        "rows": [{"cells": [r["afp"]] + ["-" if r["ranks"].get(p["key"]) is None
                                         else str(r["ranks"][p["key"]]) for p in periods],
                  "tones": [None] + ["pos" if r["ranks"].get(p["key"]) == 1
                                     else "neg" if r["ranks"].get(p["key"]) == len(rows) else None
                                     for p in periods],
                  "bold": r["afp"] == ctx.house} for r in rows],
        "note": "Newest on the left. Each month is its close against the prior month's close.",
    }


# ---- Benchmarks --------------------------------------------------------------

@block("bench.windows", "Benchmarks", "table", "Benchmark performance windows",
       "The benchmark, the house fund and the fund's excess over the standard windows, "
       "with the tracking error and information ratio of each window.", params=[P_BENCH])
def bench_windows(ctx: Context, params: dict) -> dict:
    b = ctx.benchmark(params)
    w = benchmarks.windows(b["procode"], ctx.day)
    if not w or not w.get("control"):
        raise BlockError(f"{b['display_name']} has no computed levels at the control date.")
    cols = w["columns"]

    def cell(r, c):
        v = r["values"].get(c[0])
        if r["kind"] == "te":
            return fmt_pct(v), None
        if r["kind"] == "ir":
            return fmt_ratio(v), tone(v, 1, 2)
        digits = 0 if r["kind"] == "excess" else 1
        return (fmt_return(v, c[2], digits),
                tone(v, 100 if c[2] == "pct" else 10000, 2 if c[2] == "pct" else digits))

    rows = []
    for r in w["rows"]:
        cells = [cell(r, c) for c in cols]
        rows.append({"cells": [r["label"]] + [x[0] for x in cells],
                     "tones": [None] + [x[1] for x in cells], "bold": r["kind"] == "excess"})
    return {"kind": "table", "subtitle": f"{b['display_name']} · control {fmt_date(w['control'])}",
            "columns": [{"label": "", "align": "left"}] + [{"label": c[1]} for c in cols],
            "rows": rows,
            "note": "Up to 6M in basis points; from YTD on in percent. Tracking error is annualized, "
                    "in percent in every column, from the daily returns inside each window; a window "
                    "is empty when the fund or the index has no data by its base date."}


@block("bench.level_chart", "Benchmarks", "chart", "Benchmark vs fund",
       "The benchmark's level next to the house fund it is assigned to, both rebased to "
       "100 at the start of the period.", params=[P_BENCH, P_PERIOD])
def bench_level_chart(ctx: Context, params: dict) -> dict:
    b = ctx.benchmark(params)
    start, end, period = ctx.span(params)
    lv = benchmarks.levels_points(b["procode"], start, end)
    lines = [{"name": b["display_name"], "points": lv["points"], "benchmark": True}]
    if b.get("fund") is not None:
        own = spp.series(b["fund"], [ctx.house], "valor_cuota", start, end)["series"]
        lines += [{"name": f"{s['afp']} F{b['fund']}", "points": s["points"], "benchmark": False}
                  for s in own if s["afp"] == ctx.house]
    based = rebase(lines)
    if not based:
        raise BlockError(f"{b['display_name']} has no levels in the period.")
    return {"kind": "chart",
            "subtitle": f"{period} · {fmt_date(based[0]['points'][0][0])} to {fmt_date(end)}",
            "traces": [_line(s["name"], s["points"], not s["benchmark"], benchmark=s["benchmark"],
                             short=short_benchmark(b.get("fund")) if s["benchmark"] else short_afp(s["name"]))
                       for s in based],
            "y_title": "Base 100"}


@block("bench.risk", "Benchmarks", "stats", "Realized risk",
       "Volatility of the benchmark and of the house fund, tracking error and information "
       "ratio over the period, annualized from daily returns.", params=[P_BENCH, P_PERIOD])
def bench_risk(ctx: Context, params: dict) -> dict:
    b = ctx.benchmark(params)
    start, end, period = ctx.span(params)
    r = benchmarks.risk(b["procode"], start, end)
    items = [{"label": f"Volatility · {b['display_name']}", "value": fmt_pct(r["volatility"])}]
    if r.get("fund"):
        items += [
            {"label": f"Volatility · {r['fund']}", "value": fmt_pct(r["fund_volatility"])},
            {"label": "Tracking error", "value": fmt_pct(r["tracking_error"])},
            {"label": "Information ratio", "value": fmt_ratio(r["information_ratio"]),
             "tone": tone(r["information_ratio"], 1, 2)},
        ]
    return {"kind": "stats", "items": items,
            "subtitle": f"{period} · {r['observations']} daily returns"
                        + (f", {fmt_date(r['from'])} to {fmt_date(r['to'])}" if r.get("from") else ""),
            "note": "Annualized. A period under 20 returns gives no figure."}


@block("bench.composition", "Benchmarks", "table", "Benchmark composition",
       "The basket in force at the control date: each constituent, its conversion and its "
       "weight.", params=[P_BENCH])
def bench_composition(ctx: Context, params: dict) -> dict:
    b = ctx.benchmark(params)
    # By the holdings struck, not by the declared date: a version governs
    # from the first date all its series have data.
    v = benchmarks.version_on(b["procode"], ctx.control)
    if v is None:
        raise BlockError(f"{b['display_name']} has no version in force at the control date.")

    def conversion(c):
        text = (f"× {c['fx_procode']}" if c["fx_procode"] else "") \
            + (f" ÷ {c['fx_divisor_procode']}" if c["fx_divisor_procode"] else "")
        return text.strip() or "-"

    return {"kind": "table",
            "subtitle": f"{b['display_name']} · version {v['version_id']}, from {fmt_date(v['effective_from'])}",
            "columns": [{"label": "Constituent", "align": "left"}, {"label": "Series", "align": "left"},
                        {"label": "Conversion", "align": "left"}, {"label": "Weight"}],
            "rows": [{"cells": [c["label"], c["procode"], conversion(c),
                                f"{c['weight'] * 100:,.2f}%"], "tones": [None] * 4, "bold": False}
                     for c in v["constituents"]]}


@block("bench.rolling_te", "Benchmarks", "chart", "Rolling tracking error",
       "The annualized tracking error of every AFP's fund against the benchmark over a "
       "moving window of daily returns.", params=[P_BENCH, P_WINDOW, P_PERIOD])
def bench_rolling_te(ctx: Context, params: dict) -> dict:
    b = ctx.benchmark(params)
    start, end, period = ctx.span(params)
    window = _window(params)
    data = benchmarks.rolling_te(b["procode"], window, start, end)
    traces = [_line(s["afp"], [[d, v * 100] for d, v in s["points"]], s["house"], short=short_afp(s["afp"]))
              for s in data["series"] if s["points"]]
    if not traces:
        raise BlockError(f"Not enough common history for a window of {window} days in {period}.")
    return {"kind": "chart", "traces": traces, "y_title": "Tracking error (annualized)",
            "y_suffix": "%", "zero": True,
            "subtitle": f"Fund {data['fund']} vs {b['display_name']} · {window}-day window · {period}"}


def _alpha(ctx: Context, params: dict) -> tuple[dict, int, str]:
    b = ctx.benchmark(params)
    start, end, period = ctx.span(params)
    window = _window(params)
    against = params.get("against") or benchmarks.AGAINST_BENCHMARK
    try:
        data = benchmarks.rolling_alpha(b["procode"], window, against, start, end)
    except ValueError as exc:
        raise BlockError(str(exc)) from None
    if not data["points"]:
        raise BlockError(f"Not enough common history for a window of {window} days in {period}.")
    return data, window, period


def _sigma_rules(stats: dict, axis: str) -> list[dict]:
    if stats.get("mean") is None:
        return []
    steps = [-2, -1, 0, 1, 2] if stats.get("std") else [0]
    return [{"axis": axis, "at": (stats["mean"] + k * (stats.get("std") or 0)) * 100,
             "label": "mean" if k == 0 else f"{'+' if k > 0 else '-'}{abs(k)}σ",
             "strong": k == 0} for k in steps]


@block("bench.rolling_alpha", "Benchmarks", "chart", "Rolling alpha",
       "The house fund's return over a moving window minus that of the benchmark or of "
       "another AFP, with its mean and standard deviations.",
       params=[P_BENCH, P_AGAINST, P_WINDOW, P_PERIOD])
def bench_rolling_alpha(ctx: Context, params: dict) -> dict:
    data, window, period = _alpha(ctx, params)
    against = (short_benchmark(data["fund"]) if data["against"] == benchmarks.AGAINST_BENCHMARK
               else short_afp(data["against"]))
    return {"kind": "chart",
            "traces": [_line(f"Alpha vs {data['reference']}",
                             [[d, v * 100] for d, v in data["points"]], True,
                             short=f"{short_afp(data['house'])} vs {against}")],
            "rules": _sigma_rules(data["stats"], "y"), "zero": True,
            "y_title": f"Alpha over {window} days", "y_suffix": "%",
            "subtitle": f"{data['house']} F{data['fund']} vs {data['reference']} · "
                        f"{window}-day window · {period}",
            "note": "Not annualized: what was won or lost in each window."}


@block("bench.alpha_distribution", "Benchmarks", "chart", "Alpha distribution",
       "How the rolling alpha has been distributed over the period, and where the last "
       "figure stands in standard deviations.",
       params=[P_BENCH, P_AGAINST, P_WINDOW, P_PERIOD])
def bench_alpha_distribution(ctx: Context, params: dict) -> dict:
    data, window, period = _alpha(ctx, params)
    s = data["stats"]
    rules = _sigma_rules(s, "x") + [{"axis": "x", "at": s["last"] * 100, "now": True,
                                     "label": f"now {fmt_sigma(s['z'])}" if s["z"] is not None else "now"}]
    return {"kind": "chart",
            "traces": [{"name": "Dates", "type": "histogram", "house": False,
                        "x": [v * 100 for _, v in data["points"]], "y": []}],
            "rules": rules, "x_title": f"Alpha over {window} days", "x_suffix": "%",
            "y_title": "Dates",
            "subtitle": f"{data['house']} F{data['fund']} vs {data['reference']} · {period} · "
                        f"{s['count']} dates"}


@block("bench.alpha_insight", "Benchmarks", "text", "Alpha insight",
       "One sentence: the current rolling alpha, how many standard deviations from its "
       "mean it stands and the share of dates at or below it.",
       params=[P_BENCH, P_AGAINST, P_WINDOW, P_PERIOD])
def bench_alpha_insight(ctx: Context, params: dict) -> dict:
    data, window, period = _alpha(ctx, params)
    s = data["stats"]
    where = "" if s["z"] is None else f", {fmt_sigma(s['z'])} from its mean"
    spread = "" if s["std"] is None else f", standard deviation {fmt_pct(s['std'])}"
    return {"kind": "text", "text": (
        f"At {fmt_date(data['points'][-1][0])} the {window}-day alpha of {data['house']} "
        f"F{data['fund']} against {data['reference']} is {fmt_pct(s['last'], signed=True)}{where} "
        f"(mean {fmt_pct(s['mean'], signed=True)}{spread}): {fmt_pct(s['percentile'])} of the "
        f"{s['count']} dates of {period} were at or below it.")}


# ---- Text --------------------------------------------------------------------

@block("text.heading", "Text", "heading", "Section heading",
       "A heading that opens a section of the sheet.", params=[P_TEXT])
def text_heading(ctx: Context, params: dict) -> dict:
    return {"kind": "heading", "text": str(params.get("text") or "").strip() or "Section"}


@block("text.note", "Text", "text", "Commentary",
       "Free text written by the team: the view, the explanation of the month, a caveat.",
       params=[P_TEXT])
def text_note(ctx: Context, params: dict) -> dict:
    text = str(params.get("text") or "").strip()
    if not text:
        raise BlockError("Write the commentary in the block's text field.")
    return {"kind": "text", "text": text}


# ---- Render ------------------------------------------------------------------

def declared_fund(fund) -> int:
    """
    The fund type a sheet or a template names, if the registry declares
    it; ValueError lists the ones there are. The readers underneath fall
    back to the first fund for one they do not know (spp.series), so a
    sheet for a fund that does not exist would print another fund's
    figures under its own heading.
    """
    funds = afps.funds()
    if not isinstance(fund, int) or isinstance(fund, bool) or fund not in funds:
        raise ValueError(
            f"The fund is a fund type number, one of {', '.join(str(f) for f in funds)}.")
    return fund


def render(sheet: dict) -> dict:
    """
    Runs every block of a sheet at one fund type and one control date.
    `sheet`: {"fund", "date" (optional), "blocks": [{"key", "title", "params"}]}.
    A block that cannot be drawn comes back as {"kind": "error", "error"}.
    """
    fund = sheet.get("fund")
    if fund is None:
        raise ValueError("Choose the fund type of the sheet.")
    ctx = Context(declared_fund(fund), sheet.get("date") or None)
    out = []
    for item in sheet.get("blocks") or []:
        spec = CATALOG.get(item.get("key"))
        title = (item.get("title") or "").strip() or (spec["title"] if spec else item.get("key"))
        base = {"key": item.get("key"), "title": title,
                **layout_of(item, spec["kind"] if spec else None)}
        if spec is None:
            out.append({**base, "kind": "error",
                        "error": f"The block '{item.get('key')}' is not in the catalog any more."})
            continue
        try:
            out.append({**base, **spec["fn"](ctx, item.get("params") or {})})
        except BlockError as exc:
            out.append({**base, "kind": "error", "error": str(exc)})
        except Exception as exc:                      # one block never takes the sheet with it
            logger.exception(f"factsheet block {item.get('key')} failed")
            out.append({**base, "kind": "error", "error": f"This block could not be computed ({exc})."})
    try:
        control = str(ctx.control)
    except BlockError:
        control = None
    return {"fund": ctx.fund, "control": control, "house": ctx.house, "blocks": out}


# ---- Templates ---------------------------------------------------------------

def validate_template(payload: dict) -> dict:
    """The template as it will be stored; ValueError names what is wrong.
    Reads no database: the fund types come from the AFP registry."""
    name = (payload.get("name") or "").strip()
    if not name:
        raise ValueError("The factsheet needs a name.")
    if len(name) > 120:
        raise ValueError("The name is too long (120 characters at most).")
    fund = payload.get("fund")
    if fund is not None:
        declared_fund(fund)
    blocks = payload.get("blocks") or []
    if len(blocks) > MAX_BLOCKS:
        raise ValueError(f"A factsheet holds {MAX_BLOCKS} blocks at most.")
    clean = []
    for i, item in enumerate(blocks, start=1):
        spec = CATALOG.get(item.get("key"))
        if spec is None:
            raise ValueError(f"Block {i}: '{item.get('key')}' is not in the catalog.")
        allowed = {p["key"] for p in spec["params"]}
        params = {k: v for k, v in (item.get("params") or {}).items()
                  if k in allowed and v not in (None, "")}
        for k, v in params.items():
            if not isinstance(v, (str, int, float)) or isinstance(v, bool):
                raise ValueError(f"Block {i}: '{k}' is not a plain value.")
            if isinstance(v, str) and len(v) > MAX_TEXT:
                raise ValueError(f"Block {i}: the text is too long ({MAX_TEXT} characters at most).")
        for field, known in (("width", WIDTHS), ("height", HEIGHTS)):
            if item.get(field) not in (None, "") and item[field] not in known:
                raise ValueError(f"Block {i}: '{item[field]}' is not a {field} "
                                 f"({', '.join(known)}).")
        clean.append({"key": spec["key"], "title": (item.get("title") or "").strip()[:160],
                      "params": params, **layout_of(item, spec["kind"])})
    orientation = (payload.get("settings") or {}).get("orientation") or "portrait"
    if orientation not in ORIENTATIONS:
        raise ValueError(f"The orientation is {' or '.join(ORIENTATIONS)}.")
    return {"name": name, "team": (payload.get("team") or "").strip()[:80],
            "description": (payload.get("description") or "").strip()[:400],
            "fund": fund, "settings": {"orientation": orientation}, "blocks": clean}


_COLUMNS = "template_id, name, team, description, fund, settings, blocks, created_at, updated_at"


def _row(r: dict) -> dict:
    return {**r, "created_at": r["created_at"].isoformat(timespec="seconds"),
            "updated_at": r["updated_at"].isoformat(timespec="seconds")}


def list_templates() -> list[dict]:
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT {_COLUMNS} FROM factsheet_template ORDER BY team, name")
        return [_row(r) for r in cur.fetchall()]


def get_template(template_id: int) -> dict | None:
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT {_COLUMNS} FROM factsheet_template WHERE template_id = %s", (template_id,))
        r = cur.fetchone()
        return _row(r) if r else None


def _taken(cur, t: dict, template_id=None) -> None:
    cur.execute("SELECT template_id FROM factsheet_template WHERE team = %s AND name = %s",
                (t["team"], t["name"]))
    r = cur.fetchone()
    if r and r["template_id"] != template_id:
        who = f" of {t['team']}" if t["team"] else ""
        raise ValueError(f"There is already a factsheet{who} called '{t['name']}'.")


def create_template(payload: dict) -> dict:
    t = validate_template(payload)
    with get_connection() as conn:
        cur = conn.cursor()
        _taken(cur, t)
        cur.execute(
            f"""
            INSERT INTO factsheet_template (name, team, description, fund, settings, blocks)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING {_COLUMNS}
            """, (t["name"], t["team"], t["description"], t["fund"],
                  Jsonb(t["settings"]), Jsonb(t["blocks"])))
        row = cur.fetchone()
        return _row(row)


def update_template(template_id: int, payload: dict) -> dict | None:
    t = validate_template(payload)
    with get_connection() as conn:
        cur = conn.cursor()
        _taken(cur, t, template_id)
        cur.execute(
            f"""
            UPDATE factsheet_template
            SET name = %s, team = %s, description = %s, fund = %s, settings = %s, blocks = %s,
                updated_at = now()
            WHERE template_id = %s
            RETURNING {_COLUMNS}
            """, (t["name"], t["team"], t["description"], t["fund"],
                  Jsonb(t["settings"]), Jsonb(t["blocks"]), template_id))
        row = cur.fetchone()
        return _row(row) if row else None


def delete_template(template_id: int) -> bool:
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM factsheet_template WHERE template_id = %s", (template_id,))
        removed = cur.rowcount > 0
        return removed
