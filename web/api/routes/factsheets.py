# web/api/routes/factsheets.py
# ---------------------------------------------------------------------------
# Factsheets: the catalog of blocks, the render of a sheet (saved or still
# being built) and the templates the teams keep.
#
# /render takes the sheet in the body and stores nothing: the editor asks
# it on every change to preview what is on screen, and the PDF is built in
# the browser from the same response.
# ---------------------------------------------------------------------------

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from web.api.routes._spp_common import iso_date
from web.api.services import factsheets as svc

router = APIRouter(prefix="/api/factsheets", tags=["factsheets"])


class BlockIn(BaseModel):
    key: str
    title: str = ""
    params: dict = {}
    # Layout: a width of the six-column grid and, for a chart, a height.
    width: str = "full"
    height: str = "normal"


class TemplateIn(BaseModel):
    name: str
    team: str = ""
    description: str = ""
    fund: int | None = None
    settings: dict = {}
    blocks: list[BlockIn] = []


class RenderIn(BaseModel):
    fund: int
    date: str | None = None
    blocks: list[BlockIn] = []


def _not_found(template_id: int) -> HTTPException:
    return HTTPException(status_code=404, detail=f"No factsheet with id {template_id}.")


@router.get("/catalog")
def get_catalog() -> dict:
    """Every block a sheet can hold, with the parameters each one takes."""
    return {"blocks": svc.catalog(), "periods": list(svc.PERIODS),
            "widths": svc.WIDTHS, "heights": list(svc.HEIGHTS),
            "orientations": list(svc.ORIENTATIONS)}


@router.post("/render")
def post_render(body: RenderIn) -> dict:
    """The sheet's blocks computed at a fund type and a control date."""
    sheet = body.model_dump()
    sheet["date"] = iso_date(sheet.get("date"))
    try:
        return svc.render(sheet)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("")
def get_templates() -> dict:
    return {"templates": svc.list_templates()}


@router.post("")
def post_template(body: TemplateIn) -> dict:
    try:
        return svc.create_template(body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/{template_id}")
def get_template(template_id: int) -> dict:
    result = svc.get_template(template_id)
    if result is None:
        raise _not_found(template_id)
    return result


@router.put("/{template_id}")
def put_template(template_id: int, body: TemplateIn) -> dict:
    try:
        result = svc.update_template(template_id, body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if result is None:
        raise _not_found(template_id)
    return result


@router.delete("/{template_id}")
def delete_template(template_id: int) -> dict:
    if not svc.delete_template(template_id):
        raise _not_found(template_id)
    return {"ok": True}
