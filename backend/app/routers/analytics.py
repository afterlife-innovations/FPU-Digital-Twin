import logging
import tempfile
from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, HTTPException, Path as ApiPath, Query, UploadFile
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.services.telemetry_analytics import read_cell_series, run_telemetry_elt

router = APIRouter(prefix="/analytics", tags=["Telemetry Analytics"])
logger = logging.getLogger(__name__)
UPLOAD_DIRECTORY = Path(__file__).resolve().parents[2] / "analytics" / "uploads"
MAX_UPLOAD_BYTES = 200 * 1024 * 1024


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


@router.post("/upload")
async def upload_analytics_csv(
    file: UploadFile = File(...),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    pack_id: Optional[str] = Query(None),
    selected_position: str = Query("S1-P1", pattern=r"^S[1-8]-P([1-9]|1[01])$"),
):
    """Analyze an uploaded telemetry CSV and remove the temporary source file."""
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not filename.lower().endswith(".csv"):
        await file.close()
        raise HTTPException(status_code=415, detail="Upload a .csv telemetry export.")

    temp_path = None
    try:
        UPLOAD_DIRECTORY.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", suffix=".csv", prefix="upload-", dir=UPLOAD_DIRECTORY, delete=False
        ) as temporary_file:
            temp_path = Path(temporary_file.name)
            size = 0
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="CSV uploads are limited to 200 MB.",
                    )
                temporary_file.write(chunk)

        if size == 0:
            raise HTTPException(status_code=422, detail="The uploaded CSV is empty.")

        result = await run_in_threadpool(
            run_telemetry_elt,
            start_date=start_date,
            end_date=end_date,
            pack_id=pack_id or settings.pack_id,
            selected_position=selected_position,
            csv_path=temp_path,
        )
        result["source"]["file_name"] = filename
        return result
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Uploaded telemetry ELT failed")
        raise HTTPException(
            status_code=500,
            detail=f"Uploaded telemetry ELT failed ({type(exc).__name__}); check backend logs.",
        ) from exc
    finally:
        await file.close()
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


@router.get("/cell/{position}")
async def get_cell_analytics(
    position: str = ApiPath(..., pattern=r"^S[1-8]-P([1-9]|1[01])$"),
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
