import logging
import base64
import gzip
import hashlib
import hmac
import json
import os
import tempfile
import zipfile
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
MAX_EXTRACTED_CSV_BYTES = 400 * 1024 * 1024
SUPPORTED_UPLOAD_SUFFIXES = (".csv", ".gz", ".zip")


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


def _safe_uploaded_filename(filename: str) -> str:
    filename = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not filename or ".." in Path(filename).parts:
        raise HTTPException(status_code=422, detail="Invalid telemetry upload filename.")
    if not filename.lower().endswith(SUPPORTED_UPLOAD_SUFFIXES):
        raise HTTPException(
            status_code=415,
            detail="Upload a .csv, .gz, or .zip telemetry export.",
        )
    return filename


def _prepare_csv_from_upload(upload_path: Path, temp_directory: Path) -> Path:
    """Convert a CSV, gzip, or zip upload into one validated temporary CSV."""
    suffix = upload_path.suffix.lower()
    if suffix == ".csv":
        return upload_path

    if suffix == ".gz":
        csv_path = temp_directory / "telemetry.csv"
        extracted_size = 0
        with gzip.open(upload_path, "rb") as source, csv_path.open("wb") as target:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                extracted_size += len(chunk)
                if extracted_size > MAX_EXTRACTED_CSV_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="The extracted telemetry CSV exceeds 400 MB.",
                    )
                target.write(chunk)
        if csv_path.stat().st_size == 0:
            raise HTTPException(status_code=422, detail="The extracted CSV is empty.")
        return csv_path

    csv_candidates = []
    with zipfile.ZipFile(upload_path, "r") as archive:
        for member in archive.infolist():
            member_name = member.filename.replace("\\", "/")
            if member.is_dir() or not member_name.lower().endswith(".csv"):
                continue
            if member_name.startswith("/") or ".." in Path(member_name).parts:
                raise HTTPException(status_code=422, detail="The ZIP contains an unsafe CSV path.")
            if member.flag_bits & 0x1:
                raise HTTPException(status_code=422, detail="Encrypted ZIP entries are not supported.")
            csv_candidates.append(member)

        if not csv_candidates:
            raise HTTPException(status_code=422, detail="The ZIP archive contains no CSV file.")
        if len(csv_candidates) > 1:
            raise HTTPException(
                status_code=422,
                detail="The ZIP archive must contain exactly one CSV file.",
            )

        member = csv_candidates[0]
        if member.file_size > MAX_EXTRACTED_CSV_BYTES:
            raise HTTPException(
                status_code=413,
                detail="The extracted telemetry CSV exceeds 400 MB.",
            )
        csv_path = temp_directory / "telemetry.csv"
        with archive.open(member, "r") as source, csv_path.open("wb") as target:
            extracted_size = 0
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                extracted_size += len(chunk)
                if extracted_size > MAX_EXTRACTED_CSV_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="The extracted telemetry CSV exceeds 400 MB.",
                    )
                target.write(chunk)

    if csv_path.stat().st_size == 0:
        raise HTTPException(status_code=422, detail="The extracted CSV is empty.")
    return csv_path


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
        "allowedContentTypes": [
            "text/csv",
            "application/csv",
            "application/gzip",
            "application/x-gzip",
            "application/zip",
            "application/x-zip-compressed",
        ],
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
    filename = _safe_uploaded_filename(filename)

    safe_pathname = pathname if pathname.startswith("telemetry-uploads/") else f"telemetry-uploads/{filename}"
    client_token = _generate_vercel_blob_client_token(safe_pathname)
    return {
        "type": "blob.generate-client-token",
        "clientToken": client_token,
    }


@router.post("/blob/analyze")
async def analyze_blob_csv(request: BlobAnalyticsRequest):
    """Download a private Vercel Blob to a temporary file and run DuckDB ELT."""
    filename = _safe_uploaded_filename(request.filename)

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
        temp_path = Path(temp_directory.name) / filename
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

        stage = "archive-extraction"
        temp_path = _prepare_csv_from_upload(
            temp_path,
            Path(temp_directory.name),
        )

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
    except (gzip.BadGzipFile, zipfile.BadZipFile, EOFError) as exc:
        logger.exception("Vercel Blob telemetry archive extraction failed")
        raise HTTPException(
            status_code=422,
            detail="The uploaded archive is invalid or corrupt.",
        ) from exc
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
    filename = _safe_uploaded_filename(file.filename or "")
    temp_path = None
    temp_directory = None
    try:
        temp_directory = tempfile.TemporaryDirectory(prefix="direct-elt-")
        temp_path = Path(temp_directory.name) / filename
        with temp_path.open("wb") as temporary_file:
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

        temp_path = _prepare_csv_from_upload(
            temp_path,
            Path(temp_directory.name),
        )
        result = await run_in_threadpool(
            run_telemetry_elt,
            start_date=start_date,
            end_date=end_date,
            pack_id=pack_id or settings.pack_id,
            selected_position=selected_position,
            csv_path=temp_path,
            database_path=Path(temp_directory.name) / "telemetry_analytics.duckdb",
        )
        result["source"]["file_name"] = filename
        return result
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (gzip.BadGzipFile, zipfile.BadZipFile, EOFError) as exc:
        raise HTTPException(
            status_code=422,
            detail="The uploaded archive is invalid or corrupt.",
        ) from exc
    except Exception as exc:
        logger.exception("Uploaded telemetry ELT failed")
        raise HTTPException(
            status_code=500,
            detail=f"Uploaded telemetry ELT failed ({type(exc).__name__}); check backend logs.",
        ) from exc
    finally:
        await file.close()
        if temp_directory is not None:
            temp_directory.cleanup()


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
