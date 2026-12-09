import logging
from datetime import date
from typing import Optional

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.services.telemetry_analytics import read_cell_series, run_telemetry_elt

router = APIRouter(prefix="/analytics", tags=["Telemetry Analytics"])
logger = logging.getLogger(__name__)


class AnalyticsRequest(BaseModel):
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    pack_id: Optional[str] = None
    selected_position: str = Field(default="S1-P1", pattern=r"^S[1-8]-P([1-9]|1[01])$")


@router.post("/run")
async def run_analytics(request: AnalyticsRequest):
    """Load/update the local DuckDB tables and analyze the selected UTC date range."""
    try:
        return await run_in_threadpool(
            run_telemetry_elt,
            request.start_date,
            request.end_date,
            request.pack_id or settings.pack_id,
            request.selected_position,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Telemetry ELT failed")
        raise HTTPException(
            status_code=500,
            detail=f"Telemetry ELT failed ({type(exc).__name__}); check backend logs.",
        ) from exc


@router.get("/cell/{position}")
async def get_cell_analytics(
    position: str = Path(..., pattern=r"^S[1-8]-P([1-9]|1[01])$"),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    pack_id: Optional[str] = Query(None),
):
    """Return the selected cell position's observer estimates for the date range."""
    try:
        return await run_in_threadpool(
            read_cell_series,
            position,
            start_date,
            end_date,
            pack_id or settings.pack_id,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
