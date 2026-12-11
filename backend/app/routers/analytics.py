import logging
import base64
import hashlib
import hmac
import json
import os
import tempfile
from urllib.parse import urlparse
from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, HTTPException, Path as ApiPath, Query, UploadFile
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from vercel import blob

from app.config import settings
from app.services.telemetry_analytics import read_cell_series, run_telemetry_elt

router = APIRouter(prefix="/analytics", tags=["Telemetry Analytics"])
logger = logging.getLogger(__name__)
UPLOAD_DIRECTORY = Path(__file__).resolve().parents[2] / "analytics" / "uploads"
MAX_UPLOAD_BYTES = 400 * 1024 * 1024
MAX_BLOB_UPLOAD_BYTES = 400 * 1024 * 1024


class BlobUploadTokenRequest(BaseModel):
    type: str
    payload: dict


class BlobAnalyticsRequest(BaseModel):
    blob_url: str
    filename: str = "telemetry_export.csv"
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    pack_id: Optional[str] = None
    selected_position: str = Field(default="S1-P1", pattern=r"^S[1-8]-P([1-9]|1[01])$")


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


def _generate_vercel_blob_client_token(pathname: str) -> str:
    token = os.getenv("BLOB_READ_WRITE_TOKEN") or os.getenv(
        "VERCEL_BLOB_READ_WRITE_TOKEN"
    )
    if not token:
        raise HTTPException(
            status_code=503,
            detail="Vercel Blob is not configured. Set BLOB_READ_WRITE_TOKEN.",
        )

    token_parts = token.split("_")
    if len(token_parts) < 4 or not token_parts[3]:
        raise HTTPException(status_code=503, detail="Vercel Blob credentials are invalid.")
    store_id = token_parts[3]

    payload = {
        "pathname": pathname,
        "allowedContentTypes": ["text/csv", "application/csv"],
        "maximumSizeInBytes": MAX_BLOB_UPLOAD_BYTES,
        "addRandomSuffix": True,
        "validUntil": int(__import__("time").time() * 1000) + 60 * 60 * 1000,
    }
    payload_segment = base64.b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    secured_key = hmac.new(
        token.encode("utf-8"),
        payload_segment.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    secured_payload = base64.b64encode(
        f"{secured_key}.{payload_segment}".encode("utf-8")
    ).decode("ascii")
    return f"vercel_blob_client_{store_id}_{secured_payload}"


@router.post("/blob/upload-token")
async def get_blob_upload_token(request: BlobUploadTokenRequest):
    """Generate a short-lived Vercel Blob client token for direct browser upload."""
    if request.type != "blob.generate-client-token":
        raise HTTPException(status_code=400, detail="Unsupported Blob upload event.")

    payload = request.payload
    pathname = str(payload.get("pathname") or "").replace("\\", "/").strip("/")
    filename = pathname.rsplit("/", 1)[-1]
    if not filename.lower().endswith(".csv"):
        raise HTTPException(status_code=415, detail="Upload a .csv telemetry export.")
    if not filename or ".." in Path(filename).parts:
        raise HTTPException(status_code=422, detail="Invalid telemetry CSV filename.")

    safe_pathname = pathname if pathname.startswith("telemetry-uploads/") else f"telemetry-uploads/{filename}"
    client_token = _generate_vercel_blob_client_token(safe_pathname)
    return {
        "type": "blob.generate-client-token",
        "clientToken": client_token,
    }


@router.post("/blob/analyze")
async def analyze_blob_csv(request: BlobAnalyticsRequest):
    """Download a private Vercel Blob to a temporary file and run DuckDB ELT."""
    filename = (request.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not filename.lower().endswith(".csv"):
        raise HTTPException(status_code=415, detail="Upload a .csv telemetry export.")

    try:
        blob_url = request.blob_url
        parsed_url = urlparse(blob_url)
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Invalid Vercel Blob URL.") from exc
    if (
        parsed_url.scheme != "https"
        or not parsed_url.hostname
        or not parsed_url.hostname.endswith(".blob.vercel-storage.com")
    ):
        raise HTTPException(status_code=422, detail="Invalid Vercel Blob URL.")

    temp_directory = None
    temp_path = None
    stage = "blob-download"
    try:
        temp_directory = tempfile.TemporaryDirectory(prefix="blob-elt-")
        temp_path = Path(temp_directory.name) / "telemetry.csv"
        with temp_path.open("wb") as temporary_file:
            async with blob.stream_blob(blob_url, access="private") as download:
                size = 0
                async for chunk in download:
                    size += len(chunk)
                    if size > MAX_BLOB_UPLOAD_BYTES:
                        raise HTTPException(
                            status_code=413,
                            detail="Blob CSV uploads are limited to 400 MB.",
                        )
                    temporary_file.write(chunk)

        if temp_path.stat().st_size == 0:
            raise HTTPException(status_code=422, detail="The uploaded Blob CSV is empty.")

        stage = "duckdb-elt"
        result = await run_in_threadpool(
            run_telemetry_elt,
            start_date=request.start_date,
            end_date=request.end_date,
            pack_id=request.pack_id or settings.pack_id,
            selected_position=request.selected_position,
            csv_path=temp_path,
            database_path=Path(temp_directory.name) / "telemetry_analytics.duckdb",
        )
        result["source"]["file_name"] = filename
        return result
    except HTTPException:
        raise
    except ValueError as exc:
        logger.exception("Vercel Blob telemetry ELT validation failed")
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        logger.exception("Vercel Blob telemetry %s storage failure", stage)
        if stage == "blob-download":
            detail = "The server could not download the Blob or allocate temporary storage."
        else:
            detail = "The temporary CSV or DuckDB storage exhausted available server disk."
        raise HTTPException(status_code=507, detail=detail) from exc
    except Exception as exc:
        logger.exception("Vercel Blob telemetry ELT failed")
        raise HTTPException(
            status_code=500,
            detail=f"Vercel Blob telemetry ELT failed ({type(exc).__name__}); check backend logs.",
        ) from exc
    finally:
        if temp_directory is not None:
            temp_directory.cleanup()
        try:
            await blob.delete_blob(request.blob_url)
        except Exception:
            logger.warning("Could not delete temporary Vercel Blob CSV: %s", request.blob_url)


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
                        detail="CSV uploads are limited to 400 MB.",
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
