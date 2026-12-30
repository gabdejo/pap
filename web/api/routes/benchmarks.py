# web/api/routes/benchmarks.py
# ---------------------------------------------------------------------------
# /api/benchmarks : the composite indices (benchmarks, targets) - which
# exist, their versioned definitions, the changelog, the constituents next
# to the index with the dates each one did not quote on, the series catalog a
# basket draws from (every price source, found by procode, name, ticker or
# ISIN, with coverage), and the writes: append a version, materialize,
# register a Bloomberg ticker.
#
# Definitions are never edited: there is no PUT here. A change is POSTed as
# a new version with its reason; a version saved by mistake can be removed
# (DELETE), which rebuilds the index from the ones that remain. The
# materialization runs in the shared background task (the frontend follows
# /api/tasks/current). The
# ticker registration writes the registry only: the series is born
# 'backfill-pending' and the Bloomberg machine fetches its history.
# ---------------------------------------------------------------------------
from __future__ import annotations

import psycopg
from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel

from src.db.onboard import SeriesConflict
from src.pipelines.analytics.benchmark.removal import BenchmarkInUse
from web.api.routes._spp_common import XLSX, iso_date
from web.api.services import benchmarks as svc
from web.api.services import task_slot as task

router = APIRouter(prefix="/api/benchmarks", tags=["benchmarks"])


class BenchmarkIn(BaseModel):
    procode: str
    display_name: str
    base_currency: str = "PEN"
    # The house fund type this index is the benchmark of (0..3); it then
    # shows inside that fund's block of the SPP return tables.
    fund: int | None = None


class ConstituentIn(BaseModel):
    label: str
    series_id: int
    weight: float
    fx_series_id: int | None = None
    # The conversion factor is fx / fx_divisor, a missing side read as 1.
    fx_divisor_series_id: int | None = None


class VersionIn(BaseModel):
    effective_from: str
    method: str = "buy_and_hold"
    rebalance_frequency: str | None = None
    change_type: str
    reason: str
    support_doc: str | None = None
    recorded_by: str | None = None
    supersedes_version_id: int | None = None
    constituents: list[ConstituentIn]


class PreviewConstituentIn(BaseModel):
    label: str = ""
    series_id: int
    # A basket being typed: the weight may still be empty.
    weight: float | None = None
    fx_series_id: int | None = None
    fx_divisor_series_id: int | None = None


class PreviewIn(BaseModel):
    constituents: list[PreviewConstituentIn]
    rows: int = 30
    # "manual" (weights drift until the next version), "daily" or another
    # frequency of fixed weights: "monthly", "quarterly", "semiannual", "annual".
    rebalance: str = "manual"


class SeriesIn(BaseModel):
    procode: str
    name: str
    parsekyable: str
    default_start_date: str
    entity_type: str = "security"
    security_type: str | None = None
    isin: str | None = None


def _not_found(procode: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"No benchmark named {procode}.")


# ---- Reads ---------------------------------------------------------------------

@router.get("")
def list_benchmarks() -> dict:
    return {"benchmarks": svc.list_benchmarks()}


@router.get("/series")
def get_series_catalog(q: str = Query(""),
                       limit: int = Query(50, ge=1, le=200)) -> dict:
    """Pickable constituent series (the pipeline spine, no model series),
    with their coverage."""
    return {"series": svc.series_catalog(q, limit)}


@router.get("/{procode}")
def get_benchmark(procode: str) -> dict:
    bench = svc.get(procode)
    if bench is None:
        raise _not_found(procode)
    return bench


@router.get("/{procode}/versions")
def get_versions(procode: str) -> dict:
    try:
        return {"versions": svc.versions(procode)}
    except LookupError:
        raise _not_found(procode) from None


@router.get("/{procode}/changelog")
def get_changelog(procode: str) -> dict:
    try:
        return {"changelog": svc.changelog(procode)}
    except LookupError:
        raise _not_found(procode) from None


@router.get("/{procode}/levels")
def get_levels(procode: str,
               date_from: str | None = Query(None, alias="from"),
               date_to: str | None = Query(None, alias="to")) -> dict:
    """The level series as [date, level] points, for the chart."""
    result = svc.levels_points(procode, iso_date(date_from), iso_date(date_to))
    if result is None:
        raise _not_found(procode)
    return result


@router.get("/{procode}/constituents")
def get_constituents(procode: str,
                     date_from: str | None = Query(None, alias="from"),
                     date_to: str | None = Query(None, alias="to")) -> dict:
    """The constituents next to the index over a window, rebased with it,
    and the dates each series - constituent or conversion leg - did not
    quote on."""
    result = svc.constituents_panel(procode, iso_date(date_from), iso_date(date_to))
    if result is None:
        raise _not_found(procode)
    return result


@router.get("/{procode}/windows")
def get_windows(procode: str, date: str | None = Query(None)) -> dict:
    """Return windows of the index, its house fund and the fund's excess,
    at a control date (the latest close when none is given)."""
    result = svc.windows(procode, iso_date(date))
    if result is None:
        raise _not_found(procode)
    return result


@router.get("/{procode}/risk")
def get_risk(procode: str,
             date_from: str | None = Query(None, alias="from"),
             date_to: str | None = Query(None, alias="to")) -> dict:
    """Realized volatility, tracking error and information ratio over a window."""
    result = svc.risk(procode, iso_date(date_from), iso_date(date_to))
    if result is None:
        raise _not_found(procode)
    return result


@router.get("/{procode}/rolling-te")
def get_rolling_te(procode: str,
                   window: int = Query(svc.ROLLING_WINDOW_DEFAULT, ge=svc.ROLLING_WINDOW_MIN,
                                       le=svc.ROLLING_WINDOW_MAX,
                                       description="daily returns in each window"),
                   date_from: str | None = Query(None, alias="from"),
                   date_to: str | None = Query(None, alias="to")) -> dict:
    """Rolling annualized tracking error of every AFP's fund against the index."""
    result = svc.rolling_te(procode, window, iso_date(date_from), iso_date(date_to))
    if result is None:
        raise _not_found(procode)
    return result


@router.get("/{procode}/rolling-alpha")
def get_rolling_alpha(procode: str,
                      window: int = Query(svc.ROLLING_WINDOW_DEFAULT, ge=svc.ROLLING_WINDOW_MIN,
                                          le=svc.ROLLING_WINDOW_MAX,
                                          description="daily returns in each window"),
                      against: str = Query(svc.AGAINST_BENCHMARK,
                                           description="benchmark, or the name of an AFP"),
                      date_from: str | None = Query(None, alias="from"),
                      date_to: str | None = Query(None, alias="to")) -> dict:
    """Rolling alpha of the house fund against the index or another AFP,
    with the distribution of the figures and where the last one stands."""
    try:
        result = svc.rolling_alpha(procode, window, against, iso_date(date_from), iso_date(date_to))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if result is None:
        raise _not_found(procode)
    return result


@router.get("/{procode}/table")
def get_table(procode: str,
              limit: int = Query(60, ge=0, le=20000, description="0 = the whole book")) -> dict:
    """The index day by day, over the book's date grid (a missing day shows)."""
    result = svc.benchmark_table(procode, limit or None)
    if result is None:
        raise _not_found(procode)
    return result


@router.get("/{procode}/export")
def get_export(procode: str,
               date_from: str | None = Query(None, alias="from"),
               date_to: str | None = Query(None, alias="to")) -> Response:
    if svc.get(procode) is None:
        raise _not_found(procode)
    return Response(svc.export_xlsx(procode, iso_date(date_from), iso_date(date_to)),
                    media_type=XLSX,
                    headers={"Content-Disposition": f"attachment; filename={procode}_levels.xlsx"})


# ---- Writes --------------------------------------------------------------------

@router.post("")
def post_benchmark(body: BenchmarkIn) -> dict:
    """Creates a benchmark (entity + level series + portfolio) or renames it,
    and assigns it to a house fund when `fund` is given."""
    try:
        return svc.create(body.procode, body.display_name, body.base_currency, body.fund)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/preview")
def post_preview(body: PreviewIn) -> dict:
    """The basket in the editor as it would price: series, conversions,
    index and daily change. Reads only; nothing is stored."""
    try:
        return svc.preview(body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/series")
def post_series(body: SeriesIn) -> dict:
    """Registers a Bloomberg ticker as a priced series, 'backfill-pending'.
    Writes the registry only; the Bloomberg machine fetches the history."""
    try:
        return svc.register_series(body.model_dump())
    except SeriesConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/{procode}/versions")
def post_version(procode: str, body: VersionIn) -> dict:
    """Appends one definition version. Never edits or deletes an existing one."""
    try:
        version_id = svc.add_version(procode, body.model_dump())
    except LookupError:
        raise _not_found(procode) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True, "version_id": version_id}


@router.delete("/{procode}")
def delete_benchmark(procode: str) -> dict:
    """Removes a benchmark with its versions, levels and fund link. The
    dashboard asks the operator to confirm before calling this; the API
    itself has no undo. Refused while the background task is busy, so a
    rebuild never writes levels of an index that is being removed."""
    # Check, then delete: the two are not one step, so a rebuild started
    # between them can still write levels for a series that is going. The
    # window is a few milliseconds and the operator would have to start
    # the rebuild from another tab; accepted for now rather than holding
    # the task slot for the delete.
    if task.status().get("active"):
        raise HTTPException(
            status_code=409,
            detail="A task is running; wait for it to finish before removing a benchmark.")
    try:
        result = svc.delete(procode)
    except LookupError:
        raise _not_found(procode) from None
    except BenchmarkInUse as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except psycopg.errors.ForeignKeyViolation as exc:
        # A table the removal does not know still holds rows of it. Nothing
        # was removed (one transaction); say which table, instead of a
        # bare error the screen cannot show.
        table = exc.diag.table_name or "another table"
        raise HTTPException(
            status_code=409,
            detail=f"Not removed: {table} still holds rows of this benchmark.") from None
    return {"ok": True, **result}


@router.delete("/{procode}/versions/{version_id}")
def delete_version(procode: str, version_id: int) -> dict:
    """Removes one version and rebuilds the index from the ones that remain,
    in the background task and in one transaction: a rebuild that fails
    leaves the version and the series as they were. The dashboard asks the
    operator to confirm before calling this. The only version of a
    benchmark is refused: remove the benchmark instead."""
    try:
        version = svc.check_version_removal(procode, version_id)
    except LookupError as exc:
        detail = str(exc) if "Version" in str(exc) else f"No benchmark named {procode}."
        raise HTTPException(status_code=404, detail=detail) from None
    except BenchmarkInUse as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    bench = svc.get(procode)
    action = f"removal of version {version['version_id']} of {bench['display_name']}"
    try:
        task.launch(action, task.with_log(svc.remove_version, procode=procode,
                                          version_id=version_id))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"ok": True, "action": action}


@router.post("/{procode}/materialize")
def post_materialize(procode: str) -> dict:
    """Regenerates the levels, valuation and holdings in the background task."""
    bench = svc.get(procode)
    if bench is None:
        raise _not_found(procode)
    if not bench["versions"]:
        raise HTTPException(
            status_code=400,
            detail=f"{bench['display_name']} has no version yet: "
                   "declare its basket before rebuilding.")
    action = f"rebuild of {bench['display_name']}"
    try:
        task.launch(action, task.with_log(svc.rebuild, procode=procode))
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"ok": True, "action": action}
