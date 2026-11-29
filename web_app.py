"""
FastAPI Web Service for FAA Approach Plate 4-Color Tactical Enhancer (`web_app.py`).

Reuses the existing cockpit UI in `desktop_ui/` and exposes HTTP endpoints
for plate browsing, custom PDF/PNG upload & non-destructive enhancement,
PNG/PDF export, FAA d-TPP & Dynon database downloads, and downloadable
Dynon `ChartData.zip` / `.duc` packages.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import multiprocessing
import os
import queue
import sqlite3
import threading
import time
import uuid
import zipfile
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Set, Tuple

import pymupdf
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field

from cli import enhance_pdf_plate, enhance_plate_image
from enhancer.compositor import export_enhanced_pdf_bytes
from enhancer.dynon_nav_downloader import (
    DEFAULT_DYNON_NAV_DIR,
    DynonNavProgress,
    download_dynon_database,
    fetch_available_dynon_databases,
)
from enhancer.faa_downloader import (
    DownloadProgress,
    download_and_extract_faa_volumes,
    fetch_available_editions_with_metadata,
    list_installed_editions,
)
from enhancer.pipeline_controller import PipelineController
from enhancer.plate_browser import DEFAULT_FAA_PDF_DIR, DTPPPlateBrowser
from recreate_airmate_chartdata import (
    DEFAULT_OUTPUT_DIR,
    DEFAULT_XML_PATH,
    RecreateProgress,
    build_chartdata,
    find_latest_dtpp_xml,
)

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
UI_DIR = BASE_DIR / "desktop_ui"
CACHE_DIR = Path(os.environ.get("FAA_CACHE_DIR", str(BASE_DIR / ".cache")))
try:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_UPLOAD_ITEMS = 20
ALLOWED_UPLOAD_EXTS = {".pdf", ".png", ".jpg", ".jpeg"}
METADATA_TTL_SECONDS = 1800  # 30 minutes
DEFAULT_ADMIN_EMAILS = "geofahm@gmail.com"


def _get_chartdata_workers() -> int:
    """Cap background ChartData worker threads so the Pi keeps cores free for live browsing."""
    try:
        raw = int(os.environ.get("CHARTDATA_MAX_WORKERS", "2"))
    except ValueError:
        raw = 2
    max_safe = max(1, (os.cpu_count() or 2) - 1)
    return max(1, min(raw, max_safe))


def _get_chartdata_nice() -> int:
    try:
        raw = int(os.environ.get("CHARTDATA_NICE", "15"))
    except ValueError:
        raw = 15
    return max(0, min(19, raw))


class _MPPipelineController:
    """Process-safe pause/resume/stop controller compatible with `PipelineController`."""

    def __init__(self, pause_event: Any, stop_event: Any) -> None:
        self._pause_event = pause_event
        self._stop_event = stop_event

    @property
    def is_stopped(self) -> bool:
        return bool(self._stop_event.is_set())

    @property
    def is_paused(self) -> bool:
        return bool(self._pause_event.is_set())

    def pause(self) -> None:
        self._pause_event.set()

    def resume(self) -> None:
        self._pause_event.clear()

    def stop(self) -> None:
        self._stop_event.set()
        self._pause_event.clear()

    def check_point(self, poll_interval: float = 0.15) -> bool:
        if self._stop_event.is_set():
            return False
        while self._pause_event.is_set():
            if self._stop_event.is_set():
                return False
            time.sleep(poll_interval)
        return not self._stop_event.is_set()


class _CompositeController:
    """Forwards pause/resume/stop signals to both in-process downloads and spawned subprocesses."""

    def __init__(self) -> None:
        self._thread_ctrl = PipelineController()
        self._mp_pause: Any = None
        self._mp_stop: Any = None

    def attach_subprocess(self, pause_event: Any, stop_event: Any) -> None:
        self._mp_pause = pause_event
        self._mp_stop = stop_event
        if self._thread_ctrl.is_stopped:
            stop_event.set()
            pause_event.clear()
        elif self._thread_ctrl.is_paused:
            pause_event.set()

    @property
    def is_stopped(self) -> bool:
        return self._thread_ctrl.is_stopped

    @property
    def is_paused(self) -> bool:
        return self._thread_ctrl.is_paused

    def pause(self) -> None:
        self._thread_ctrl.pause()
        if self._mp_pause is not None:
            self._mp_pause.set()

    def resume(self) -> None:
        self._thread_ctrl.resume()
        if self._mp_pause is not None:
            self._mp_pause.clear()

    def stop(self) -> None:
        self._thread_ctrl.stop()
        if self._mp_stop is not None:
            self._mp_stop.set()
        if self._mp_pause is not None:
            self._mp_pause.clear()

    def check_point(self, poll_interval: float = 0.15) -> bool:
        return self._thread_ctrl.check_point(poll_interval=poll_interval)


def _chartdata_worker_entry(
    xml_path_str: str,
    faa_dir_str: str,
    out_dir_str: str,
    format_type: str,
    png_mode: str,
    dpi: int,
    workers: int,
    nice_level: int,
    progress_q: Any,
    pause_event: Any,
    stop_event: Any,
) -> None:
    """Isolated low-priority child-process entrypoint for CPU-bound ChartData generation."""
    for env_var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[env_var] = "1"
    try:
        os.nice(nice_level)
    except Exception:
        pass
    try:
        import cv2
        cv2.setNumThreads(1)
    except Exception:
        pass

    ctrl = _MPPipelineController(pause_event, stop_event)
    last_emit = [0.0]

    def _cb(p: RecreateProgress) -> None:
        now = time.time()
        if p.stage != "complete" and (now - last_emit[0]) < 0.30 and p.completed < p.total:
            return
        last_emit[0] = now
        try:
            progress_q.put_nowait(
                {
                    "type": "progress",
                    "stage": p.stage,
                    "completed": int(p.completed),
                    "total": int(p.total),
                    "speed_per_sec": float(p.speed_per_sec),
                    "eta_seconds": float(p.eta_seconds),
                    "message": str(p.message),
                }
            )
        except Exception:
            pass

    try:
        summary = build_chartdata(
            xml_path=Path(xml_path_str),
            faa_data_dir=Path(faa_dir_str),
            output_dir=Path(out_dir_str),
            output_format=format_type,
            png_mode=png_mode,
            dpi=dpi,
            workers=workers,
            progress_callback=_cb,
            controller=ctrl,
        )
        if ctrl.is_stopped or summary.get("stopped"):
            progress_q.put({"type": "stopped"})
        else:
            progress_q.put(
                {
                    "type": "complete",
                    "summary": {
                        "total_charts": int(summary.get("total_charts", 0)),
                        "airports": int(summary.get("total_airports", 0)),
                        "time": f"{float(summary.get('total_time', 0.0)):.1f}s",
                        "output_dir": out_dir_str,
                    },
                }
            )
    except Exception as exc:
        try:
            progress_q.put({"type": "error", "error": str(exc)})
        except Exception:
            pass
        raise


def _get_admin_emails() -> Set[str]:
    raw = os.environ.get("ADMIN_EMAILS", DEFAULT_ADMIN_EMAILS)
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _enforce_admin_auth() -> bool:
    return os.environ.get("ENFORCE_ADMIN_AUTH", "false").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _get_request_email(request: Request) -> Optional[str]:
    email = request.headers.get("cf-access-authenticated-user-email", "").strip().lower()
    return email or None


def _is_admin_request(request: Request) -> bool:
    email = _get_request_email(request)
    if email is not None:
        return email in _get_admin_emails()
    return not _enforce_admin_auth()


def require_admin(request: Request) -> None:
    if not _is_admin_request(request):
        raise HTTPException(
            status_code=403,
            detail="Admin privileges required to trigger server downloads or builds.",
        )

app = FastAPI(
    title="FAA Plate Enhancer",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

if (UI_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(UI_DIR / "assets")), name="assets")

# ---------------------------------------------------------------------------
# Thread-safe Singletons, Upload Store, External Metadata Cache, Pipeline State
# ---------------------------------------------------------------------------
_browser_lock = threading.Lock()
_browser_instance: Optional[DTPPPlateBrowser] = None

_upload_lock = threading.Lock()
_upload_store: OrderedDict[str, Dict[str, Any]] = OrderedDict()

_meta_cache_lock = threading.Lock()
_editions_cache: Tuple[float, List[Dict[str, str]]] = (0.0, [])
_dynon_dbs_cache: Tuple[float, List[Dict[str, Any]]] = (0.0, [])

_pipeline_lock = threading.Lock()
_controller: Optional[PipelineController] = None
_zip_build_lock = threading.Lock()


def _initial_pipeline_state() -> Dict[str, Any]:
    return {
        "running": False,
        "is_paused": False,
        "is_stopped": False,
        "stage": "idle",
        "status": "Ready",
        "progress": 0.0,
        "speed": "--",
        "eta": "--",
        "volume": "--",
        "completed": 0,
        "total": 0,
        "error": None,
        "summary": None,
        "updated_at": time.time(),
    }


_pipeline_state: Dict[str, Any] = _initial_pipeline_state()


def get_browser() -> DTPPPlateBrowser:
    global _browser_instance
    with _browser_lock:
        if _browser_instance is None:
            _browser_instance = DTPPPlateBrowser(data_dir=DEFAULT_FAA_PDF_DIR)
        return _browser_instance


def _asset_hash(filename: str) -> str:
    target = UI_DIR / filename
    if not target.is_file():
        return "0"
    return hashlib.sha256(target.read_bytes()).hexdigest()[:12]


def _get_cached_editions() -> List[Dict[str, str]]:
    global _editions_cache
    now = time.time()
    with _meta_cache_lock:
        ts, cached = _editions_cache
        if cached and (now - ts) < METADATA_TTL_SECONDS:
            return cached
    try:
        fresh = fetch_available_editions_with_metadata()
    except Exception as exc:
        logger.warning("Failed to fetch FAA editions: %s", exc)
        fresh = []
    with _meta_cache_lock:
        if fresh:
            _editions_cache = (time.time(), fresh)
            return fresh
        return _editions_cache[1]


def _get_cached_dynon_dbs() -> List[Dict[str, Any]]:
    global _dynon_dbs_cache
    now = time.time()
    with _meta_cache_lock:
        ts, cached = _dynon_dbs_cache
        if cached and (now - ts) < METADATA_TTL_SECONDS:
            return cached
    try:
        fresh = fetch_available_dynon_databases()
    except Exception as exc:
        logger.warning("Failed to fetch Dynon nav databases: %s", exc)
        fresh = []
    with _meta_cache_lock:
        if fresh:
            _dynon_dbs_cache = (time.time(), fresh)
            return fresh
        return _dynon_dbs_cache[1]


def _resolve_catalog_pdf(pdf_path: str) -> Path:
    if not pdf_path or not isinstance(pdf_path, str):
        raise HTTPException(status_code=400, detail="Missing pdf_path")
    base_dir = DEFAULT_FAA_PDF_DIR.resolve()
    try:
        candidate = Path(pdf_path).resolve()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid pdf_path") from exc

    if not candidate.is_relative_to(base_dir):
        raise HTTPException(status_code=400, detail="pdf_path outside FAA catalog directory")
    if candidate.suffix.lower() != ".pdf":
        raise HTTPException(status_code=400, detail="Catalog file must be a .pdf")
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="Catalog PDF not found")
    return candidate


def _store_upload(filename: str, ext: str, data: bytes) -> str:
    upload_id = uuid.uuid4().hex
    with _upload_lock:
        _upload_store[upload_id] = {
            "filename": filename,
            "ext": ext.lower(),
            "data": data,
            "created_at": time.time(),
        }
        _upload_store.move_to_end(upload_id)
        while len(_upload_store) > MAX_UPLOAD_ITEMS:
            _upload_store.popitem(last=False)
    return upload_id


def _get_upload(upload_id: str) -> Dict[str, Any]:
    if not upload_id:
        raise HTTPException(status_code=400, detail="Missing upload_id")
    with _upload_lock:
        item = _upload_store.get(upload_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Uploaded plate expired or not found. Please re-upload.")
        _upload_store.move_to_end(upload_id)
        return item


def _to_b64_png(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _chart_sort_key(chart) -> Tuple[int, str, str]:
    code = (chart.chart_code or "").upper()
    if code in ("IAP", "IAC", "DAU"):
        group = 0
    elif code == "APD":
        group = 1
    elif code in ("DP", "ODP"):
        group = 2
    elif code in ("STR", "STAR"):
        group = 3
    elif code == "MIN":
        group = 4
    elif code == "HOT":
        group = 5
    elif code == "LAH":
        group = 6
    else:
        group = 7
    return (group, chart.chart_name, chart.file_name)


def _serialize_chart(c) -> Dict[str, Any]:
    return {
        "chart_code": c.chart_code,
        "chart_name": c.chart_name,
        "file_name": c.file_name,
        "pdf_path": str(c.file_path),
        "exists": c.exists,
        "label": c.display_label,
        "is_approach": c.chart_code.upper() in ("IAP", "IAC", "DAU"),
    }


def _list_artifacts() -> Dict[str, Any]:
    duc_files: List[Dict[str, Any]] = []
    if DEFAULT_DYNON_NAV_DIR.is_dir():
        for p in sorted(
            DEFAULT_DYNON_NAV_DIR.glob("*.duc"),
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        ):
            if p.is_file():
                st = p.stat()
                duc_files.append(
                    {
                        "name": p.name,
                        "size_bytes": st.st_size,
                        "modified_iso": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                        "download_url": f"/api/artifacts/duc/{p.name}",
                    }
                )

    sqlite_path = DEFAULT_OUTPUT_DIR / "Plates" / "Plates.sqlite"
    chartdata_info: Dict[str, Any] = {
        "available": False,
        "db_size_bytes": 0,
        "plate_count": 0,
        "modified_iso": None,
        "download_url": "/api/artifacts/chartdata.zip",
    }
    if sqlite_path.is_file():
        st = sqlite_path.stat()
        plate_count = 0
        try:
            conn = sqlite3.connect(str(sqlite_path))
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM charts")
            row = cur.fetchone()
            plate_count = int(row[0]) if row else 0
            conn.close()
        except Exception:
            plate_count = 0
        chartdata_info.update(
            {
                "available": True,
                "db_size_bytes": st.st_size,
                "plate_count": plate_count,
                "modified_iso": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            }
        )

    return {
        "duc_files": duc_files,
        "chartdata": chartdata_info,
        "installed_editions": list_installed_editions(DEFAULT_FAA_PDF_DIR),
    }


def _catalog_snapshot(b: DTPPPlateBrowser) -> Dict[str, Any]:
    available = b.is_available
    return {
        "is_catalog_available": available,
        "cycle": b.cycle if available else "",
        "from_edate": b.from_edate if available else "",
        "to_edate": b.to_edate if available else "",
        "total_airports": len(b._airports) if available else 0,
    }


def _pipeline_snapshot() -> Dict[str, Any]:
    with _pipeline_lock:
        return dict(_pipeline_state)


def _update_pipeline_state(**updates: Any) -> None:
    with _pipeline_lock:
        _pipeline_state.update(updates)
        _pipeline_state["updated_at"] = time.time()


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------
class RenderRequest(BaseModel):
    pdf_path: Optional[str] = None
    upload_id: Optional[str] = None
    colors: Optional[List[str]] = None
    categories: Optional[List[str]] = None
    approaches: Optional[List[str]] = None
    opacity: float = Field(default=1.0, ge=0.1, le=2.0)
    chart_code: Optional[str] = None
    view_mode: Literal["original", "enhanced", "split"] = "enhanced"


class ExportRequest(BaseModel):
    pdf_path: Optional[str] = None
    upload_id: Optional[str] = None
    format_type: Literal["png", "pdf"] = "png"
    colors: Optional[List[str]] = None
    categories: Optional[List[str]] = None
    approaches: Optional[List[str]] = None
    opacity: float = Field(default=1.0, ge=0.1, le=2.0)
    chart_code: Optional[str] = None


class PipelineStartRequest(BaseModel):
    action: Literal["download_only", "generate_only", "both"]
    edition: str = Field(default="261029", min_length=4, max_length=16)
    format_type: Literal["png", "pdf"] = "png"
    png_mode: Literal["enhanced", "standard"] = "enhanced"
    dpi: int = Field(default=200, ge=100, le=350)
    delete_zips: bool = True
    force: bool = False
    include_nav: bool = False
    nav_url: str = ""
    nav_filename: str = ""


class DynonNavDownloadRequest(BaseModel):
    url: str = Field(min_length=8, max_length=1000)
    filename: str = Field(min_length=4, max_length=255)
    force: bool = False


# ---------------------------------------------------------------------------
# Synchronous Plate Render & Export Helpers (executed in asyncio.to_thread)
# ---------------------------------------------------------------------------
def _render_pdf_sync(
    pdf_source: Path | bytes,
    stem: str,
    colors: Optional[List[str]],
    categories: Optional[List[str]],
    approaches: Optional[List[str]],
    opacity: float,
    chart_code: Optional[str],
    view_mode: str,
) -> Dict[str, Any]:
    is_approach = chart_code.upper() in ("IAP", "IAC", "DAU") if chart_code else True

    if view_mode == "original":
        doc = (
            pymupdf.open(stream=pdf_source, filetype="pdf")
            if isinstance(pdf_source, (bytes, bytearray))
            else pymupdf.open(str(pdf_source))
        )
        try:
            page = doc[0]
            pix = page.get_pixmap(matrix=pymupdf.Matrix(2.5, 2.5), alpha=False)
            png_bytes = pix.tobytes(output="png")
            w, h = pix.width, pix.height
        finally:
            doc.close()

        orig_b64 = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
        return {
            "success": True,
            "original_image": orig_b64,
            "enhanced_image": None,
            "briefing": (
                "### Official FAA Chart\n\n"
                "Viewing standard official plate. Switch to **Enhanced** or **Split** "
                "view to generate 4-color tactical highlights."
            ),
            "chart_name": stem,
            "width": w,
            "height": h,
            "highlights_count": 0,
            "is_approach": is_approach,
            "document_type": chart_code or ("IAP" if is_approach else "STANDARD"),
        }

    enabled_colors = set(colors) if colors is not None else {"CYAN", "MAGENTA", "AMBER", "RED"}
    cats = categories or ["A", "B"]
    appr = approaches or ["LPV", "LNAV/VNAV"]

    composited, _overlay, highlights, metadata, briefing_md, locked_base = enhance_pdf_plate(
        pdf_source,
        dpi_scale=2.5,
        aircraft_categories=cats,
        target_approaches=appr,
        enabled_colors=enabled_colors,
        opacity_scale=opacity,
        chart_code=chart_code,
        return_base=True,
    )

    return {
        "success": True,
        "enhanced_image": _to_b64_png(composited),
        "original_image": _to_b64_png(locked_base),
        "briefing": briefing_md,
        "chart_name": stem,
        "width": composited.width,
        "height": composited.height,
        "highlights_count": len(highlights),
        "is_approach": getattr(metadata, "is_approach_plate", True),
        "document_type": getattr(metadata, "document_type", chart_code or "IAP"),
    }


def _render_raster_sync(
    raw_bytes: bytes,
    stem: str,
    colors: Optional[List[str]],
    categories: Optional[List[str]],
    approaches: Optional[List[str]],
    opacity: float,
    chart_code: Optional[str],
    view_mode: str,
) -> Dict[str, Any]:
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
    orig_b64 = _to_b64_png(img)

    if view_mode == "original":
        return {
            "success": True,
            "original_image": orig_b64,
            "enhanced_image": None,
            "briefing": (
                "### Uploaded Plate\n\n"
                "Viewing uploaded plate image. Switch to **Enhanced** or **Split** "
                "view to generate 4-color tactical highlights."
            ),
            "chart_name": stem,
            "width": img.width,
            "height": img.height,
            "highlights_count": 0,
            "is_approach": True,
            "document_type": chart_code or "IAP",
        }

    enabled_colors = set(colors) if colors is not None else {"CYAN", "MAGENTA", "AMBER", "RED"}
    cats = categories or ["A", "B"]
    appr = approaches or ["LPV", "LNAV/VNAV"]

    composited, _overlay, highlights, metadata, briefing_md = enhance_plate_image(
        img,
        ocr_backend="pytesseract",
        aircraft_categories=cats,
        target_approaches=appr,
        enabled_colors=enabled_colors,
        opacity_scale=opacity,
        chart_code=chart_code,
    )

    return {
        "success": True,
        "enhanced_image": _to_b64_png(composited),
        "original_image": orig_b64,
        "briefing": briefing_md,
        "chart_name": stem,
        "width": composited.width,
        "height": composited.height,
        "highlights_count": len(highlights),
        "is_approach": getattr(metadata, "is_approach_plate", True),
        "document_type": getattr(metadata, "document_type", chart_code or "IAP"),
    }


def _export_pdf_or_raster_sync(
    pdf_source: Optional[Path | bytes],
    raster_bytes: Optional[bytes],
    stem: str,
    format_type: str,
    colors: Optional[List[str]],
    categories: Optional[List[str]],
    approaches: Optional[List[str]],
    opacity: float,
    chart_code: Optional[str],
) -> Tuple[bytes, str, str]:
    enabled_colors = set(colors) if colors is not None else {"CYAN", "MAGENTA", "AMBER", "RED"}
    cats = categories or ["A", "B"]
    appr = approaches or ["LPV", "LNAV/VNAV"]

    if pdf_source is not None:
        composited, overlay, _, _, _ = enhance_pdf_plate(
            pdf_source,
            dpi_scale=3.0,
            aircraft_categories=cats,
            target_approaches=appr,
            enabled_colors=enabled_colors,
            opacity_scale=opacity,
            chart_code=chart_code,
        )
        if format_type == "png":
            buf = io.BytesIO()
            composited.save(buf, format="PNG")
            return buf.getvalue(), "image/png", f"enhanced_{stem}.png"

        raw_pdf = (
            bytes(pdf_source)
            if isinstance(pdf_source, (bytes, bytearray))
            else Path(pdf_source).read_bytes()
        )
        pdf_out = export_enhanced_pdf_bytes(raw_pdf, overlay)
        return pdf_out, "application/pdf", f"enhanced_{stem}.pdf"

    assert raster_bytes is not None
    img = Image.open(io.BytesIO(raster_bytes)).convert("RGBA")
    composited, _overlay, _, _, _ = enhance_plate_image(
        img,
        ocr_backend="pytesseract",
        aircraft_categories=cats,
        target_approaches=appr,
        enabled_colors=enabled_colors,
        opacity_scale=opacity,
        chart_code=chart_code,
    )
    buf = io.BytesIO()
    composited.save(buf, format="PNG")
    png_bytes = buf.getvalue()
    if format_type == "png":
        return png_bytes, "image/png", f"enhanced_{stem}.png"

    # Embed enhanced raster into a single-page PDF
    doc = pymupdf.open()
    try:
        page = doc.new_page(width=float(composited.width), height=float(composited.height))
        page.insert_image(page.rect, stream=png_bytes)
        pdf_out = doc.tobytes(deflate=True)
    finally:
        doc.close()
    return pdf_out, "application/pdf", f"enhanced_{stem}.pdf"


# ---------------------------------------------------------------------------
# UI Static Routes (matching desktop_ui relative asset paths)
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def serve_index() -> HTMLResponse:
    index_path = UI_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=500, detail="UI index.html not found")
    html = index_path.read_text(encoding="utf-8")
    html = html.replace('href="style.css"', f'href="style.css?v={_asset_hash("style.css")}"', 1)
    html = html.replace('src="app.js"', f'src="app.js?v={_asset_hash("app.js")}"', 1)
    return HTMLResponse(content=html, headers={"Cache-Control": "no-cache"})


@app.get("/style.css")
def serve_css() -> FileResponse:
    css_path = UI_DIR / "style.css"
    if not css_path.is_file():
        raise HTTPException(status_code=404, detail="style.css not found")
    return FileResponse(css_path, media_type="text/css")


@app.get("/app.js")
def serve_js() -> FileResponse:
    js_path = UI_DIR / "app.js"
    if not js_path.is_file():
        raise HTTPException(status_code=404, detail="app.js not found")
    return FileResponse(js_path, media_type="application/javascript")


# ---------------------------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------------------------
@app.get("/api/health")
def api_health() -> Dict[str, Any]:
    b = get_browser()
    snap = _catalog_snapshot(b)
    return {
        "status": "ok",
        "catalog_available": snap["is_catalog_available"],
        "cycle": snap["cycle"],
        "airports": snap["total_airports"],
    }


@app.get("/api/init")
async def api_init(request: Request) -> Dict[str, Any]:
    b = get_browser()
    snap = _catalog_snapshot(b)

    default_airport = None
    default_charts: List[Dict[str, Any]] = []
    if snap["is_catalog_available"]:
        e16_matches = b.filter_airports(search_query="E16", only_with_iac=False)
        apt = e16_matches[0] if e16_matches else (b._airports[0] if b._airports else None)
        if apt is not None:
            default_airport = {
                "id": apt.airport_name_id,
                "ident": apt.icao_ident or apt.apt_ident,
                "name": apt.airport_name,
                "city": apt.city,
                "state": apt.state_code,
                "iac_count": apt.iac_count,
                "label": apt.display_label,
            }
            charts = b.get_charts_for_airport(apt.airport_name_id)
            charts.sort(key=_chart_sort_key)
            default_charts = [_serialize_chart(c) for c in charts]

    editions = await asyncio.to_thread(_get_cached_editions)
    dynon_dbs: List[Dict[str, Any]] = []

    latest_xml = find_latest_dtpp_xml(DEFAULT_FAA_PDF_DIR) or DEFAULT_XML_PATH

    return {
        "mode": "web",
        "user_email": _get_request_email(request),
        "is_admin": _is_admin_request(request),
        "is_catalog_available": snap["is_catalog_available"],
        "cycle": snap["cycle"],
        "from_edate": snap["from_edate"],
        "to_edate": snap["to_edate"],
        "total_airports": snap["total_airports"],
        "installed_editions": list_installed_editions(DEFAULT_FAA_PDF_DIR),
        "chartdata_workers": _get_chartdata_workers(),
        "xml_path": str(b.xml_path) if b.xml_path else str(latest_xml),
        "faa_dir": str(DEFAULT_FAA_PDF_DIR),
        "output_dir": str(DEFAULT_OUTPUT_DIR),
        "dynon_nav_dir": str(DEFAULT_DYNON_NAV_DIR),
        "dynon_databases": dynon_dbs,
        "available_editions": editions,
        "default_airport": default_airport,
        "default_charts": default_charts,
        "artifacts": _list_artifacts(),
        "pipeline": _pipeline_snapshot(),
    }


@app.get("/api/airports")
def api_search_airports(q: str = "", limit: int = 15) -> List[Dict[str, Any]]:
    b = get_browser()
    if not b.is_available:
        return []
    safe_limit = max(1, min(100, limit))
    matches = b.filter_airports(search_query=q, only_with_iac=False)[:safe_limit]
    return [
        {
            "id": a.airport_name_id,
            "ident": a.icao_ident or a.apt_ident,
            "name": a.airport_name,
            "city": a.city,
            "state": a.state_code,
            "iac_count": a.iac_count,
            "label": a.display_label,
        }
        for a in matches
    ]


@app.get("/api/airports/{airport_id}/charts")
def api_get_airport_charts(airport_id: str) -> List[Dict[str, Any]]:
    b = get_browser()
    if not b.is_available:
        return []
    charts = b.get_charts_for_airport(airport_id)
    charts.sort(key=_chart_sort_key)
    return [_serialize_chart(c) for c in charts]


@app.post("/api/render")
async def api_render_plate(req: RenderRequest) -> Dict[str, Any]:
    if req.upload_id:
        item = _get_upload(req.upload_id)
        stem = Path(item["filename"]).stem
        if item["ext"] == ".pdf":
            return await asyncio.to_thread(
                _render_pdf_sync,
                item["data"],
                stem,
                req.colors,
                req.categories,
                req.approaches,
                req.opacity,
                req.chart_code,
                req.view_mode,
            )
        return await asyncio.to_thread(
            _render_raster_sync,
            item["data"],
            stem,
            req.colors,
            req.categories,
            req.approaches,
            req.opacity,
            req.chart_code,
            req.view_mode,
        )

    if req.pdf_path:
        catalog_pdf = _resolve_catalog_pdf(req.pdf_path)
        return await asyncio.to_thread(
            _render_pdf_sync,
            catalog_pdf,
            catalog_pdf.stem,
            req.colors,
            req.categories,
            req.approaches,
            req.opacity,
            req.chart_code,
            req.view_mode,
        )

    raise HTTPException(status_code=400, detail="Either pdf_path or upload_id must be provided")


@app.post("/api/upload")
async def api_upload_plate(
    file: UploadFile = File(...),
    view_mode: str = Form("enhanced"),
    colors: Optional[str] = Form(None),
) -> Dict[str, Any]:
    raw_name = Path(file.filename or "plate.pdf").name
    ext = Path(raw_name).suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTS:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Allowed formats: .pdf, .png, .jpg, .jpeg",
        )

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 25 MB)")

    safe_mode = view_mode if view_mode in ("original", "enhanced", "split") else "enhanced"
    parsed_colors = (
        [c.strip().upper() for c in colors.split(",") if c.strip()]
        if colors is not None
        else None
    )

    upload_id = _store_upload(raw_name, ext, data)
    stem = Path(raw_name).stem

    try:
        if ext == ".pdf":
            rendered = await asyncio.to_thread(
                _render_pdf_sync,
                data,
                stem,
                parsed_colors,
                ["A", "B"],
                ["LPV", "LNAV/VNAV"],
                1.0,
                "IAP",
                safe_mode,
            )
        else:
            rendered = await asyncio.to_thread(
                _render_raster_sync,
                data,
                stem,
                parsed_colors,
                ["A", "B"],
                ["LPV", "LNAV/VNAV"],
                1.0,
                "IAP",
                safe_mode,
            )
    except Exception as exc:
        logger.exception("Failed processing uploaded plate %s", raw_name)
        raise HTTPException(status_code=400, detail=f"Failed to process uploaded plate: {exc}") from exc

    rendered["upload_id"] = upload_id
    rendered["filename"] = raw_name
    rendered["is_pdf"] = ext == ".pdf"
    return rendered


@app.post("/api/export")
async def api_export_plate(req: ExportRequest) -> Response:
    if req.upload_id:
        item = _get_upload(req.upload_id)
        stem = Path(item["filename"]).stem
        if item["ext"] == ".pdf":
            out_bytes, media_type, dl_name = await asyncio.to_thread(
                _export_pdf_or_raster_sync,
                item["data"],
                None,
                stem,
                req.format_type,
                req.colors,
                req.categories,
                req.approaches,
                req.opacity,
                req.chart_code,
            )
        else:
            out_bytes, media_type, dl_name = await asyncio.to_thread(
                _export_pdf_or_raster_sync,
                None,
                item["data"],
                stem,
                req.format_type,
                req.colors,
                req.categories,
                req.approaches,
                req.opacity,
                req.chart_code,
            )
    elif req.pdf_path:
        catalog_pdf = _resolve_catalog_pdf(req.pdf_path)
        out_bytes, media_type, dl_name = await asyncio.to_thread(
            _export_pdf_or_raster_sync,
            catalog_pdf,
            None,
            catalog_pdf.stem,
            req.format_type,
            req.colors,
            req.categories,
            req.approaches,
            req.opacity,
            req.chart_code,
        )
    else:
        raise HTTPException(status_code=400, detail="Either pdf_path or upload_id must be provided")

    return Response(
        content=out_bytes,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
    )


# ---------------------------------------------------------------------------
# Background FAA / Dynon Pipeline & Artifact Downloads
# ---------------------------------------------------------------------------
def _validate_duc_target(filename: str) -> Path:
    clean_name = Path(filename).name
    if not clean_name or clean_name != filename or not clean_name.lower().endswith(".duc"):
        raise HTTPException(status_code=400, detail="Invalid .duc filename")
    base_dir = DEFAULT_DYNON_NAV_DIR.resolve()
    target = (base_dir / clean_name).resolve()
    if not target.is_relative_to(base_dir):
        raise HTTPException(status_code=400, detail="Invalid .duc path")
    return target


@app.post("/api/pipeline/start", dependencies=[Depends(require_admin)])
def api_pipeline_start(req: PipelineStartRequest) -> Dict[str, Any]:
    global _controller
    with _pipeline_lock:
        if _pipeline_state["running"]:
            raise HTTPException(status_code=409, detail="Pipeline is already running")

        if req.include_nav and req.nav_url:
            if not req.nav_url.startswith("https://"):
                raise HTTPException(status_code=400, detail="nav_url must use https://")
            if req.nav_filename:
                _validate_duc_target(req.nav_filename)

        controller = _CompositeController()
        _controller = controller
        _pipeline_state.update(
            {
                "running": True,
                "is_paused": False,
                "is_stopped": False,
                "stage": "starting",
                "status": "Starting pipeline...",
                "progress": 0.0,
                "speed": "--",
                "eta": "--",
                "volume": "--",
                "completed": 0,
                "total": 0,
                "error": None,
                "summary": None,
                "updated_at": time.time(),
            }
        )

    def _worker() -> None:
        global _controller
        try:
            target_faa = DEFAULT_FAA_PDF_DIR
            target_out = DEFAULT_OUTPUT_DIR
            target_nav = DEFAULT_DYNON_NAV_DIR
            target_faa.mkdir(parents=True, exist_ok=True)
            target_out.mkdir(parents=True, exist_ok=True)
            target_nav.mkdir(parents=True, exist_ok=True)

            # Strictly cap ChartData workers so the Pi keeps cores free for live plate browsing
            pi_workers = _get_chartdata_workers()
            nice_level = _get_chartdata_nice()

            if req.include_nav and req.nav_url:
                if not controller.check_point():
                    _update_pipeline_state(
                        running=False,
                        is_stopped=True,
                        stage="stopped",
                        status="🛑 Pipeline stopped by user",
                    )
                    return

                nav_fname = Path(req.nav_filename or req.nav_url.split("/")[-1]).name
                _validate_duc_target(nav_fname)
                _update_pipeline_state(
                    stage="downloading",
                    status=f"Downloading Dynon Nav DB: {nav_fname}...",
                    progress=0.0,
                )

                def _nav_cb(p: DynonNavProgress) -> None:
                    pct = (p.bytes_downloaded / max(1, p.total_bytes)) if p.total_bytes > 0 else 0.0
                    _update_pipeline_state(
                        stage="download",
                        status=p.message,
                        progress=pct,
                        speed=f"{p.speed_bps / 1024 / 1024:.2f} MB/s",
                        eta=f"{p.eta_seconds:.0f}s",
                        volume=p.filename,
                    )

                download_dynon_database(
                    url=req.nav_url,
                    dest_dir=target_nav,
                    filename=nav_fname,
                    progress_callback=_nav_cb,
                    skip_if_exists=not req.force,
                    prune_old=True,
                )

            xml_path = None
            dl_res: Dict[str, Any] = {}
            if req.action in ("download_only", "both"):
                if not controller.check_point():
                    _update_pipeline_state(
                        running=False,
                        is_stopped=True,
                        stage="stopped",
                        status="🛑 Pipeline stopped by user",
                    )
                    return

                _update_pipeline_state(
                    stage="downloading",
                    status=f"Starting FAA d-TPP download (Cycle {req.edition})...",
                    progress=0.0,
                )

                def _dl_cb(p: DownloadProgress) -> None:
                    pct = (
                        min(
                            1.0,
                            (p.volume_index - 1 + (p.bytes_downloaded / max(1, p.total_bytes)))
                            / max(1, p.total_volumes),
                        )
                        if p.total_bytes > 0
                        else 0.0
                    )
                    _update_pipeline_state(
                        stage="download",
                        status=p.message,
                        progress=pct,
                        speed=(
                            f"{p.speed_bps / 1024 / 1024:.2f} MB/s"
                            if p.stage == "downloading"
                            else f"{p.speed_bps:.1f} files/s"
                        ),
                        eta=f"{p.eta_seconds:.0f}s",
                        volume=f"{p.volume} ({p.volume_index}/{p.total_volumes})",
                    )

                dl_res = download_and_extract_faa_volumes(
                    edition=req.edition.strip(),
                    target_dir=target_faa,
                    delete_zips_after_extract=req.delete_zips,
                    progress_callback=_dl_cb,
                    controller=controller,
                    skip_if_exists=not req.force,
                    prune_old=True,
                )

                if controller.is_stopped or dl_res.get("stopped"):
                    _update_pipeline_state(
                        running=False,
                        is_stopped=True,
                        stage="stopped",
                        status="🛑 Download stopped by user",
                    )
                    return

                xml_path = dl_res.get("xml_path")
                get_browser().refresh()

            if req.action in ("generate_only", "both"):
                if not controller.check_point():
                    _update_pipeline_state(
                        running=False,
                        is_stopped=True,
                        stage="stopped",
                        status="🛑 Pipeline stopped by user",
                    )
                    return

                requested_xml = target_faa / f"DDTPPE_{req.edition.strip()}" / "d-TPP_Metafile.xml"
                if not xml_path:
                    xml_path = requested_xml if requested_xml.is_file() else (find_latest_dtpp_xml(target_faa) or DEFAULT_XML_PATH)

                _update_pipeline_state(
                    stage="generating",
                    status=f"Running background ChartData build ({pi_workers} CPU cores, low priority)...",
                    progress=0.0,
                    volume=f"{pi_workers} cores (nice {nice_level})",
                )

                ctx = multiprocessing.get_context("spawn")
                progress_q = ctx.Queue()
                mp_pause = ctx.Event()
                mp_stop = ctx.Event()
                controller.attach_subprocess(mp_pause, mp_stop)

                proc = ctx.Process(
                    target=_chartdata_worker_entry,
                    args=(
                        str(xml_path),
                        str(target_faa),
                        str(target_out),
                        req.format_type,
                        req.png_mode,
                        int(req.dpi),
                        pi_workers,
                        nice_level,
                        progress_q,
                        mp_pause,
                        mp_stop,
                    ),
                    daemon=True,
                )
                proc.start()

                final_msg: Optional[Dict[str, Any]] = None
                while proc.is_alive() or not progress_q.empty():
                    try:
                        msg = progress_q.get(timeout=0.5)
                    except queue.Empty:
                        continue

                    mtype = msg.get("type")
                    if mtype == "progress":
                        total = max(0, int(msg.get("total", 0)))
                        completed = max(0, int(msg.get("completed", 0)))
                        pct = min(1.0, completed / max(1, total)) if total > 0 else 0.0
                        eta_s = float(msg.get("eta_seconds", 0.0))
                        spd = float(msg.get("speed_per_sec", 0.0))
                        _update_pipeline_state(
                            stage="generate",
                            status=f"[{str(msg.get('stage', 'generate')).upper()}] {msg.get('message', '')}",
                            progress=pct,
                            speed=f"{spd:.1f} pl/s",
                            eta=f"{eta_s:.0f}s",
                            completed=completed,
                            total=total,
                            volume=f"{pi_workers} cores (nice {nice_level})",
                        )
                    elif mtype in ("complete", "stopped", "error"):
                        final_msg = msg

                proc.join(timeout=10)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=5)

                if (final_msg and final_msg.get("type") == "stopped") or controller.is_stopped:
                    _update_pipeline_state(
                        running=False,
                        is_stopped=True,
                        stage="stopped",
                        status="🛑 Generation stopped by user",
                    )
                    return

                if final_msg and final_msg.get("type") == "error":
                    _update_pipeline_state(
                        running=False,
                        stage="error",
                        status=f"Error: {final_msg.get('error', 'Generation failed')}",
                        error=str(final_msg.get("error", "Generation failed")),
                    )
                    return

                if final_msg is None:
                    exit_code = proc.exitcode
                    _update_pipeline_state(
                        running=False,
                        stage="error",
                        status=f"Error: Background ChartData worker exited unexpectedly (code {exit_code})",
                        error=f"Background worker exited with code {exit_code}",
                    )
                    return

                # Invalidate cached zip so next download rebuilds fresh package
                cached_zip = CACHE_DIR / "ChartData.zip"
                if cached_zip.is_file():
                    try:
                        cached_zip.unlink()
                    except Exception:
                        pass

                gen_summary = dict(final_msg.get("summary") or {})
                gen_summary["skipped_download"] = bool(dl_res.get("skipped", False))
                gen_summary["pruned"] = dl_res.get("pruned", [])
                gen_summary["workers"] = pi_workers

                _update_pipeline_state(
                    running=False,
                    stage="complete",
                    status="Finished! ChartData package ready for download.",
                    progress=1.0,
                    summary=gen_summary,
                )
            else:
                skipped = bool(dl_res.get("skipped", False))
                pruned = dl_res.get("pruned", [])
                if skipped:
                    msg = f"Cycle {req.edition.strip()} is already on server (skipped duplicate download)."
                elif pruned:
                    msg = f"Download complete! Catalog indexed (pruned {len(pruned)} old folder(s))."
                else:
                    msg = "Download complete! Catalog indexed."
                _update_pipeline_state(
                    running=False,
                    stage="complete",
                    status=msg,
                    progress=1.0,
                    summary={
                        "edition": req.edition.strip(),
                        "skipped": skipped,
                        "pruned": pruned,
                    },
                )
        except Exception as exc:
            logger.exception("Pipeline background error")
            _update_pipeline_state(
                running=False,
                stage="error",
                status=f"Error: {exc}",
                error=str(exc),
            )
        finally:
            with _pipeline_lock:
                _controller = None

    threading.Thread(target=_worker, daemon=True).start()
    return {"success": True, "pipeline": _pipeline_snapshot()}


@app.get("/api/pipeline/status")
def api_pipeline_status() -> Dict[str, Any]:
    b = get_browser()
    state = _pipeline_snapshot()
    state["catalog"] = _catalog_snapshot(b)
    state["artifacts"] = _list_artifacts()
    state["chartdata_workers"] = _get_chartdata_workers()
    return state


@app.post("/api/pipeline/pause", dependencies=[Depends(require_admin)])
def api_pipeline_pause() -> Dict[str, Any]:
    with _pipeline_lock:
        if _controller and _pipeline_state["running"]:
            _controller.pause()
            _pipeline_state["is_paused"] = True
            _pipeline_state["updated_at"] = time.time()
            return {"success": True, "is_paused": True}
    return {"success": False, "error": "No active pipeline to pause"}


@app.post("/api/pipeline/resume", dependencies=[Depends(require_admin)])
def api_pipeline_resume() -> Dict[str, Any]:
    with _pipeline_lock:
        if _controller and _pipeline_state["running"]:
            _controller.resume()
            _pipeline_state["is_paused"] = False
            _pipeline_state["updated_at"] = time.time()
            return {"success": True, "is_paused": False}
    return {"success": False, "error": "No active pipeline to resume"}


@app.post("/api/pipeline/stop", dependencies=[Depends(require_admin)])
def api_pipeline_stop() -> Dict[str, Any]:
    with _pipeline_lock:
        if _controller and _pipeline_state["running"]:
            _controller.stop()
            _pipeline_state["is_stopped"] = True
            _pipeline_state["updated_at"] = time.time()
            return {"success": True, "is_stopped": True}
    return {"success": False, "error": "No active pipeline to stop"}


@app.post("/api/dynon-nav/download", dependencies=[Depends(require_admin)])
def api_dynon_nav_download(req: DynonNavDownloadRequest) -> Dict[str, Any]:
    if not req.url.startswith("https://"):
        raise HTTPException(status_code=400, detail="Download URL must use https://")
    target_path = _validate_duc_target(req.filename)

    with _pipeline_lock:
        if _pipeline_state["running"]:
            raise HTTPException(status_code=409, detail="Another download/pipeline task is already running")
        _pipeline_state.update(
            {
                "running": True,
                "is_paused": False,
                "is_stopped": False,
                "stage": "download",
                "status": f"Downloading Dynon DB: {target_path.name}...",
                "progress": 0.0,
                "speed": "--",
                "eta": "--",
                "volume": target_path.name,
                "error": None,
                "summary": None,
                "updated_at": time.time(),
            }
        )

    def _worker() -> None:
        try:
            DEFAULT_DYNON_NAV_DIR.mkdir(parents=True, exist_ok=True)
            already_present = (
                not req.force
                and target_path.is_file()
                and target_path.stat().st_size > 0
            )

            def _cb(p: DynonNavProgress) -> None:
                pct = (p.bytes_downloaded / max(1, p.total_bytes)) if p.total_bytes > 0 else 0.0
                _update_pipeline_state(
                    stage="download",
                    status=p.message,
                    progress=pct,
                    speed=f"{p.speed_bps / 1024 / 1024:.2f} MB/s",
                    eta=f"{p.eta_seconds:.0f}s",
                    volume=p.filename,
                )

            saved_file = download_dynon_database(
                url=req.url,
                dest_dir=DEFAULT_DYNON_NAV_DIR,
                filename=target_path.name,
                progress_callback=_cb,
                skip_if_exists=not req.force,
                prune_old=True,
            )
            done_msg = (
                f"{saved_file.name} is already on server (skipped duplicate download)."
                if already_present
                else f"Completed! Downloaded {saved_file.name}"
            )
            _update_pipeline_state(
                running=False,
                stage="complete",
                status=done_msg,
                progress=1.0,
                summary={"saved_file": saved_file.name, "skipped": already_present},
            )
        except Exception as exc:
            logger.exception("Dynon nav download error")
            _update_pipeline_state(
                running=False,
                stage="error",
                status=f"Error: {exc}",
                error=str(exc),
            )

    threading.Thread(target=_worker, daemon=True).start()
    return {"success": True, "pipeline": _pipeline_snapshot()}


@app.get("/api/artifacts")
def api_list_artifacts() -> Dict[str, Any]:
    return _list_artifacts()


@app.get("/api/artifacts/duc/{filename}")
def api_download_duc(filename: str) -> FileResponse:
    target = _validate_duc_target(filename)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Dynon .duc file not found")
    return FileResponse(
        path=target,
        media_type="application/octet-stream",
        filename=target.name,
    )


def _build_chartdata_zip_sync() -> Path:
    sqlite_path = DEFAULT_OUTPUT_DIR / "Plates" / "Plates.sqlite"
    if not sqlite_path.is_file():
        raise HTTPException(status_code=404, detail="ChartData package has not been generated yet")

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = CACHE_DIR / "ChartData.zip"
    tmp_zip = CACHE_DIR / f"ChartData.{uuid.uuid4().hex}.tmp.zip"

    with _zip_build_lock:
        if zip_path.is_file() and zip_path.stat().st_mtime >= sqlite_path.stat().st_mtime:
            return zip_path

        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
                for root, _dirs, files in os.walk(DEFAULT_OUTPUT_DIR):
                    for fname in files:
                        fpath = Path(root) / fname
                        arcname = Path("ChartData") / fpath.relative_to(DEFAULT_OUTPUT_DIR)
                        zf.write(fpath, arcname=str(arcname))
            os.replace(tmp_zip, zip_path)
        finally:
            if tmp_zip.exists():
                try:
                    tmp_zip.unlink()
                except Exception:
                    pass
    return zip_path


@app.get("/api/artifacts/chartdata.zip")
async def api_download_chartdata_zip() -> FileResponse:
    zip_path = await asyncio.to_thread(_build_chartdata_zip_sync)
    return FileResponse(
        path=zip_path,
        media_type="application/zip",
        filename="ChartData.zip",
    )
