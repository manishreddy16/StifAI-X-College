from __future__ import annotations

import logging
import os
import re
import threading
from contextlib import ExitStack
from pathlib import Path
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastapi import FastAPI, BackgroundTasks, UploadFile, File, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from api import db
from api import source_registry as source_registry_service
from api.artifact_storage import (
    StorageError,
    get_storage,
    storage_backend,
)
from api.retrieval import (
    MAX_USER_DOCUMENT_CHARS,
    answer_question,
    describe_serving,
    get_index_status,
    load_latest_report,
    reload_index,
    legacy_retrieval_enabled,
    openrouter_is_configured,
    hold_index_activation,
    release_index_activation,
)
from api.startup_diagnostics import startup_phase
from api.request_limits import RequestBodyLimitMiddleware, SecurityHeadersMiddleware
from ingestion.fast_ingestion import (
    cleanup_inventory_backup,
    restore_inventory,
    run_ingestion as run_fast_ingestion,
)
from ingestion.runner_lock import IngestionAlreadyRunning, ingestion_lock, ingestion_lock_is_held
from api.campus import ADMIN_ONLY, install_campus_routes

load_dotenv()
ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIST = ROOT / "frontend" / "dist"

app = FastAPI(title="STIF.ai SVCE College Assistant", version="0.1.0")
LOGGER = logging.getLogger(__name__)

# Supports the existing 10 MiB upload endpoint plus multipart framing while
# bounding JSON and chunked request bodies before framework parsing.
app.add_middleware(RequestBodyLimitMiddleware, max_bytes=12 * 1024 * 1024)
app.add_middleware(SecurityHeadersMiddleware)


def configured_cors_origins() -> list[str]:
    """Exact browser origins allowed to use credentialed API requests."""
    raw = os.getenv("STIF_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
    origins = [item.strip().rstrip("/") for item in raw.split(",") if item.strip()]
    for origin in origins:
        try:
            parsed = urlsplit(origin)
            valid_local = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}
            valid_https = parsed.scheme == "https" and bool(parsed.hostname)
            valid_shape = bool(parsed.netloc) and not parsed.username and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment
            _ = parsed.port
        except ValueError:
            valid_local = valid_https = valid_shape = False
        if not (valid_shape and (valid_local or valid_https)):
            raise RuntimeError("STIF_CORS_ORIGINS must contain explicit HTTPS origins or local development origins.")
    return origins


def configured_allowed_hosts() -> list[str]:
    """Return explicit Host header names; proxy host wildcards are not accepted."""
    raw = os.getenv("STIF_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver")
    hosts = [item.strip().lower() for item in raw.split(",") if item.strip()]
    pattern = re.compile(r"(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)")
    if not hosts or any(not pattern.fullmatch(host) or ".." in host for host in hosts):
        raise RuntimeError("STIF_ALLOWED_HOSTS must contain explicit hostnames; wildcard hosts are not allowed.")
    return hosts


app.add_middleware(TrustedHostMiddleware, allowed_hosts=configured_allowed_hosts())


def enforce_production_database() -> None:
    """Prevent a deployment explicitly marked production from silently using SQLite."""
    if os.getenv("STIF_ENV", "").strip().lower() in {"prod", "production"} and db.database_backend() != "postgres":
        raise RuntimeError("STIF_ENV=production requires PostgreSQL through STIF_DATABASE_URL.")


def ingestion_disabled() -> bool:
    """Whether ingestion and manual index activation are disabled for this process."""
    return os.getenv("STIF_DISABLE_INGESTION", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


@app.on_event("startup")
def _check_production_database() -> None:
    enforce_production_database()
    if storage_backend() == "r2" and legacy_retrieval_enabled():
        try:
            with startup_phase(LOGGER, "s3.materialize_active") as phase:
                result = get_storage().materialize_active()
                for key in ("files", "bytes"):
                    value = result.get(key)
                    if isinstance(value, int):
                        phase[key] = value
        except StorageError:
            raise RuntimeError("Persistent knowledge-artifact storage is unavailable.") from None
        if not result.get("generation"):
            raise RuntimeError("Persistent knowledge-artifact storage has no active generation.")
        with startup_phase(LOGGER, "retrieval.reload_index") as phase:
            index_status = reload_index()
            chunks = index_status.get("chunks_loaded")
            if isinstance(chunks, int):
                phase["chunks"] = chunks

# Permit the local Vite frontend to call this API.
app.add_middleware(
    CORSMiddleware,
    allow_origins=configured_cors_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Requested-With"],
)

# Student enquiries, authentication and admin dashboard APIs (see api/campus.py).
install_campus_routes(app)

if (FRONTEND_DIST / "assets").is_dir():
    app.mount(
        "/assets",
        StaticFiles(directory=str(FRONTEND_DIST / "assets")),
        name="frontend-assets",
    )

_ingest_lock = threading.Lock()
_pending_ingestion_lock_context = None
_ingest_state: dict[str, Any] = {
    "status": "idle",
    "message": "No ingestion job started in this process.",
}


def _sync_source_registry(observations: list[dict[str, Any]], *, active_urls: set[str] | None = None) -> dict[str, Any]:
    with db.session() as conn:
        return source_registry_service.register_discovery(conn, observations, active_urls=active_urls)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=3000)
    attachment_text: str | None = Field(default=None, max_length=MAX_USER_DOCUMENT_CHARS)
    attachment_name: str | None = Field(default=None, max_length=255)
    prior_user_messages: list[str] = Field(default_factory=list)

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Please enter a text question.")
        if not re.search(r"[^\W_]", stripped, re.UNICODE):
            raise ValueError("Please enter a text question.")
        return stripped

    @field_validator("prior_user_messages")
    @classmethod
    def validate_prior_user_messages(cls, value: list[str]) -> list[str]:
        if len(value) > 4 or any(not item.strip() or len(item) > 500 for item in value):
            raise ValueError("Conversation context must contain at most four non-empty user messages of 500 characters each.")
        if sum(len(item) for item in value) > 1200:
            raise ValueError("Conversation context exceeds 1,200 characters.")
        return value


class ChatResponse(BaseModel):
    answer: str
    sources: list[dict[str, str]] = []
    mode: str = "retrieval"


MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".pdf", ".docx", ".png", ".jpg", ".jpeg", ".webp"}

def _extract_uploaded_text(filename: str, content: bytes) -> tuple[str, str]:
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=415, detail="Unsupported file type.")
    if suffix in {".txt", ".md", ".csv", ".json"}:
        return content.decode("utf-8-sig", errors="replace"), suffix[1:]
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(content))
            return "\n\n".join(page.extract_text() or "" for page in reader.pages), "pdf"
        except Exception as exc:
            raise HTTPException(status_code=422, detail="Could not read this PDF. It may be invalid or password-protected.") from exc
    if suffix == ".docx":
        try:
            from docx import Document
            doc = Document(BytesIO(content))
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows: parts.append(" | ".join(cell.text.strip() for cell in row.cells))
            return "\n".join(parts), "docx"
        except Exception as exc:
            raise HTTPException(status_code=422, detail="Could not read this DOCX document.") from exc
    if suffix in {".png", ".jpg", ".jpeg", ".webp"}:
        try:
            from PIL import Image
            import pytesseract
            return pytesseract.image_to_string(Image.open(BytesIO(content)).convert("RGB")), "image-ocr"
        except ImportError as exc:
            raise HTTPException(status_code=503, detail="Image OCR needs Pillow, pytesseract, and the Tesseract OCR application installed on the backend computer.") from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail="Could not read text from this image. Try a clearer image.") from exc
    raise HTTPException(status_code=415, detail="Unsupported file type.")


@app.get("/", response_class=HTMLResponse)
def home():
    built_index = FRONTEND_DIST / "index.html"
    if not built_index.is_file():
        return HTMLResponse(
            "<main><h1>STIF Campus AI</h1><p>The production frontend has not been built. "
            "For development, start the Vite frontend with <code>npm run dev</code>; "
            "for production, run <code>npm run build</code> in the frontend directory.</p></main>",
            status_code=503,
        )
    return built_index.read_text(encoding="utf-8")


@app.get("/health")
def health():
    index = get_index_status()  # also picks up a newly published index
    return {
        "status": "ok",
        "project": "STIF.ai SVCE College Assistant",
        "college": os.getenv(
            "COLLEGE_NAME",
            "Sri Venkateswara College of Engineering, Tirupati",
        ),
        "chunks_loaded": index["chunks_loaded"],
        "index_ready": index["index_ready"],
        "llm_configured": openrouter_is_configured(),
    }


@app.get("/ready")
def readiness(response: Response):
    """Readiness probe: liveness remains separate; database details are never returned."""
    response.headers["Cache-Control"] = "no-store"
    try:
        with db.session() as conn:
            conn.execute("SELECT 1").fetchone()
        if storage_backend() == "r2" and not get_storage().check_ready():
            raise RuntimeError("Artifact storage unavailable")
    except Exception:
        response.status_code = 503
        return {"status": "not_ready"}
    return {"status": "ready"}


@app.post("/api/v1/chat", response_model=ChatResponse)
def chat(request: ChatRequest):
    result = answer_question(
        request.message.strip(),
        user_document_text=request.attachment_text,
        user_document_name=request.attachment_name,
        prior_user_messages=request.prior_user_messages,
    )
    return ChatResponse(**result)


@app.post("/api/v1/files/extract")
async def extract_uploaded_file(file: UploadFile = File(...)):
    filename = Path(file.filename or "upload").name
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if not content: raise HTTPException(status_code=400, detail="The uploaded file is empty.")
    if len(content) > MAX_UPLOAD_BYTES: raise HTTPException(status_code=413, detail="Maximum upload size is 10 MB.")
    text, file_type = _extract_uploaded_text(filename, content)
    if len(text) > MAX_USER_DOCUMENT_CHARS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"This file contains more than {MAX_USER_DOCUMENT_CHARS:,} characters of extracted text. "
                "No text was discarded. Split the document into smaller files and try again."
            ),
        )
    return {"filename": filename, "file_type": file_type, "text": text}


@app.get("/api/v1/ingest/status", dependencies=ADMIN_ONLY)
def ingestion_status():
    return {
        "job": dict(_ingest_state),
        "last_report": load_latest_report(),
        # What is actually being served now, independent of the job outcome.
        "serving": get_index_status(),
    }


@app.get("/api/v1/index/status")
def index_status():
    """State of the index currently served (not of the last ingestion job)."""
    return get_index_status()


@app.post("/api/v1/index/reload", dependencies=ADMIN_ONLY)
def index_reload():
    """Load the latest published index without restarting.

    If the new files are missing, empty or invalid, the last known-good index
    keeps serving and ``last_error`` explains why.
    """
    if ingestion_disabled():
        raise HTTPException(status_code=503, detail="Index reload is disabled for this deployment.")
    lock_held = ingestion_lock_is_held(ROOT / "data" / ".fast_ingestion.lock")
    pending = bool(_ingest_state.get("activation_pending"))
    if lock_held and not pending:
        raise HTTPException(status_code=409, detail="Ingestion publication is in progress; retry after the job finishes.")
    try:
        if storage_backend() == "r2":
            get_storage().materialize_active()
    except StorageError:
        raise HTTPException(status_code=503, detail="Knowledge index storage is temporarily unavailable.") from None
    result = reload_index()
    report = _ingest_state.get("report", {})
    if pending:
        if _ingest_state.get("activation_durable"):
            expected = ROOT / "data" / "index_fast" / "chunks.jsonl"
            activated = describe_serving(expected, report.get("sha256"))
        elif storage_backend() == "r2":
            # Failed R2 publication leaves the old manifest authoritative.
            # Materialize/reload above; release only after that old generation
            # is serving cleanly again.
            state = get_index_status()
            previous = _ingest_state.get("pre_ingestion_serving", {})
            activated = {"serving_published_index": bool(
                state.get("index_ready")
                and state.get("source") == previous.get("source")
                and state.get("sha256") == previous.get("sha256")
                and not state.get("serving_stale")
            )}
        else:
            activated = {"serving_published_index": False}
        if activated.get("serving_published_index"):
            release_index_activation()
            cleanup_inventory_backup(report.get("inventory_backup_path"))
            report.pop("inventory_backup_path", None)
            if _ingest_state.get("activation_durable"):
                _ingest_state.update(status="completed", activation_pending=False,
                                     serving_published_index=True, serving_reason=None)
            else:
                _ingest_state.update(
                    status="failed", activation_pending=False,
                    message="The new R2 generation was not activated; the previous index is restored.",
                    serving_published_index=False,
                )
            _release_pending_ingestion_lock()
    elif result.get("index_ready"):
        release_index_activation()
    return result


def _rollback_fast_candidate(report: dict[str, Any]) -> None:
    """Restore local index and source inventory before releasing retrieval."""
    from ingestion.index_publisher import rollback_index, sha256_of

    index_dir = ROOT / "data" / "index_fast"
    backup = report.get("backup")
    if backup:
        rollback_index(index_dir, backup)
    else:
        live = index_dir / "chunks.jsonl"
        digest = report.get("sha256")
        if live.is_file() and digest and sha256_of(live) == digest:
            live.unlink()
    inventory_backup = report.get("inventory_backup_path")
    if report.get("inventory_changed") or inventory_backup or (
        "inventory_existed_before" in report and "inventory_changed" not in report
    ):
        restore_inventory(
            ROOT / "data" / "fast_active_sources.json",
            existed=bool(report.get("inventory_existed_before")),
            backup_path=inventory_backup,
        )
        report.pop("inventory_backup_path", None)
        report["inventory_changed"] = False
    reload_index()


def _release_pending_ingestion_lock() -> None:
    global _pending_ingestion_lock_context
    context = _pending_ingestion_lock_context
    _pending_ingestion_lock_context = None
    if context is not None:
        context.close()


def _run_ingest_task(start_url: str, max_pages: int):
    global _ingest_state
    if ingestion_disabled():
        _ingest_state = {
            "status": "disabled",
            "message": "Ingestion is disabled for this deployment.",
        }
        return
    activation_held = False
    durable_generation_activated = False
    runner_lock_context = None
    runner_lock_held = False
    previous_serving = None
    try:
        _ingest_state.update(status="running", message="Ingestion is running.")
        runner_lock_context = ExitStack()
        runner_lock_context.enter_context(ingestion_lock(ROOT / "data" / ".fast_ingestion.lock"))
        runner_lock_held = True
        runner_lock_context.enter_context(ingestion_lock(ROOT / "data" / ".fast_index_activation.lock"))
        previous_serving = get_index_status(refresh=False)
        _ingest_state = {"status": "running", "message": "Ingestion is running.",
                         "pre_ingestion_serving": previous_serving}
        hold_index_activation()
        activation_held = True
        report = run_fast_ingestion(start_url=start_url, max_pages=max_pages,
                                     defer_inventory_backup_cleanup=True,
                                     acquire_lock=False, hold_activation_lock=False,
                                     registry_sync=_sync_source_registry)
        if not report.get("published"):
            # Build finished but failed validation: the live index is unchanged.
            _ingest_state.update(
                status="unpublished",
                message=(
                    "Ingestion finished but the new index was NOT published; "
                    "the previous index is still active. "
                    f"Reason: {report.get('reason', 'unknown')}"
                ),
                report=report,
            )
            release_index_activation()
            activation_held = False
            return
        if storage_backend() == "r2":
            try:
                artifact_storage = get_storage()
                publication = artifact_storage.publish_local()
                published_generation = publication.get("generation") if isinstance(publication, dict) else None
                if not isinstance(published_generation, str) or not published_generation:
                    raise RuntimeError("Artifact publication did not return an active generation.")
                # Hydrate the just-activated pair locally so the generation
                # marker, snapshot, and retrieval index move together.
                materialized = artifact_storage.materialize_active()
                if materialized.get("generation") != published_generation:
                    raise RuntimeError("Materialized artifact generation differs from the publication.")
                durable_generation_activated = True
            except Exception as exc:
                # Driver/transaction failures also need to restore the local
                # index; never surface third-party or database error details.
                import logging
                logging.getLogger("api.artifact_storage").error(
                    "Artifact generation publication failed (error_type=%s).", type(exc).__name__
                )
                # Do not report the new index as active when its durable generation
                # was not switched. Restore the prior known-good index locally.
                try:
                    _rollback_fast_candidate(report)
                    release_index_activation()
                    activation_held = False
                except Exception:
                    pass
                _ingest_state.update(
                    status="failed",
                    message="Could not confirm durable knowledge-generation publication; synchronize the active generation before retrying.",
                    report=report,
                    activation_pending=activation_held,
                    activation_durable=durable_generation_activated,
                    pre_ingestion_serving=previous_serving,
                )
                return
        reload_index()
        published_path = ROOT / "data" / "index_fast" / "chunks.jsonl"
        serving = describe_serving(published_path, report.get("sha256"))
        if serving["serving_published_index"]:
            release_index_activation()
            activation_held = False
            cleanup_inventory_backup(report.get("inventory_backup_path"))
            report.pop("inventory_backup_path", None)
            status, message = "completed", (
                "Ingestion finished and the new index was published and is being served."
            )
        else:
            status, message = "published_not_serving", (
                "Ingestion finished, but retrieval did not confirm the exact published fast index. "
                f"{serving['serving_reason']}"
            )
            if not durable_generation_activated:
                try:
                    _rollback_fast_candidate(report)
                    release_index_activation()
                    activation_held = False
                except Exception:
                    pass
        _ingest_state.update(
            status=status,
            message=message,
            serving_published_index=serving["serving_published_index"],
            serving_source=serving["serving_source"],
            serving_reason=serving["serving_reason"],
            serving_last_error=serving["last_error"],
            report=report,
            activation_pending=activation_held,
            activation_durable=durable_generation_activated,
            pre_ingestion_serving=previous_serving,
        )
    except Exception as exc:
        if isinstance(exc, IngestionAlreadyRunning):
            _ingest_state.update(status="running", message="An ingestion job is already running on this host.")
        else:
            _ingest_state.update(status="failed", message=str(exc))
        if activation_held:
            report = locals().get("report") or getattr(exc, "report", {})
            if report:
                _ingest_state.update(report=report, activation_durable=durable_generation_activated)
            if not durable_generation_activated:
                try:
                    if report.get("published"):
                        _rollback_fast_candidate(report)
                    release_index_activation()
                    activation_held = False
                except Exception:
                    LOGGER.exception("Fast-index rollback did not complete; retrieval activation remains held.")
            if activation_held:
                _ingest_state.update(activation_pending=True,
                                     activation_durable=durable_generation_activated)
    finally:
        if runner_lock_held and runner_lock_context is not None:
            if activation_held:
                global _pending_ingestion_lock_context
                _pending_ingestion_lock_context = runner_lock_context
            else:
                runner_lock_context.close()


@app.post("/api/v1/ingest/run", dependencies=ADMIN_ONLY)
def start_ingestion(
    background_tasks: BackgroundTasks,
    max_pages: int | None = None,
):
    global _ingest_state

    if ingestion_disabled():
        raise HTTPException(status_code=503, detail="Ingestion is disabled for this deployment.")
    if (os.getenv("STIF_ENV", "").strip().lower() in {"prod", "production"}
            and os.getenv("STIF_INGESTION_SINGLE_INSTANCE_CONFIRMED", "").strip() != "1"):
        raise HTTPException(
            status_code=503,
            detail="Ingestion is disabled until a single-instance deployment is explicitly confirmed.",
        )
    if _ingest_state.get("activation_pending"):
        return {"status": "running", "message": "Resolve the pending index activation before starting another ingestion."}

    if _ingest_state.get("status") in {"queued", "running"}:
        return {
            "status": "running",
            "message": "An ingestion job is already running.",
        }

    if not _ingest_lock.acquire(blocking=False):
        return {
            "status": "running",
            "message": "An ingestion job is already running.",
        }

    def wrapped():
        try:
            _run_ingest_task(
                os.getenv("START_URL", "https://svce.edu.in/"),
                max_pages or int(os.getenv("MAX_PAGES", "500")),
            )
        finally:
            _ingest_lock.release()

    _ingest_state = {"status": "queued", "message": "Ingestion job queued."}
    background_tasks.add_task(wrapped)
    return {
        "status": "queued",
        "message": "Ingestion job queued. Check /api/v1/ingest/status.",
    }
