"""
FAA d-TPP Raw Data Downloader & Extractor (`enhancer/faa_downloader.py`).

Downloads official FAA d-TPP volume zip archives (DDTPPA..E) from:
https://aeronav.faa.gov/upload_313-d/terminal/
and extracts them directly into the target FAA PDF data directory:
e.g. /Users/GFahmy/Documents/RV-7/Software/sv_software/FAA_pdf_data/DDTPPE_261001/d-TPP_Metafile.xml
"""

from __future__ import annotations

import os
import re
import shutil
import ssl
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from enhancer.pipeline_controller import PipelineController

FAA_DTPP_WEBPAGE = "https://www.faa.gov/air_traffic/flight_info/aeronav/digital_products/dtpp/"
FAA_BASE_URL = "https://aeronav.faa.gov/upload_313-d/terminal"
DEFAULT_VOLUMES = ["A", "B", "C", "D", "E"]
DEFAULT_EDITION = "261001"


@dataclass
class DownloadProgress:
    stage: str  # "connecting", "downloading", "extracting", "complete", "error"
    volume: str  # e.g. "DDTPPA"
    volume_index: int  # 1-based (e.g. 1)
    total_volumes: int  # e.g. 5
    bytes_downloaded: int
    total_bytes: int
    speed_bps: float
    elapsed_seconds: float
    eta_seconds: float
    message: str
    is_success: bool = True


def get_ssl_context() -> ssl.SSLContext:
    """Create a reliable SSL context supporting macOS python installations."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        try:
            return ssl.create_default_context()
        except Exception:
            return ssl._create_unverified_context()


def fetch_available_editions_with_metadata(timeout: float = 8.0) -> List[Dict[str, str]]:
    """
    Scrape official FAA d-TPP website to detect available cycle edition codes
    and their effective date ranges (from HTML table captions).
    Returns list of dicts: [{'edition': '261029', 'date_range': 'Oct 29 2026 – Nov 26 2026', 'label': '...'}]
    """
    results: List[Dict[str, str]] = []
    seen: Set[str] = set()

    try:
        ctx = get_ssl_context()
        req = urllib.request.Request(
            FAA_DTPP_WEBPAGE,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
        )
        with urllib.request.urlopen(req, context=ctx, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        # Match table captions followed by DDTPPA_xxxxxx.zip
        pattern = re.compile(
            r"<caption[^>]*>(.*?)</caption>.*?DDTPPA_(\d{6})\.zip",
            re.DOTALL | re.IGNORECASE,
        )
        matches = pattern.findall(html)
        for caption, ed in matches:
            if ed not in seen:
                seen.add(ed)
                clean_cap = re.sub(r"&ndash;|&mdash;", " – ", caption)
                clean_cap = re.sub(r"\s+", " ", clean_cap).strip()
                results.append({
                    "edition": ed,
                    "date_range": clean_cap,
                    "label": f"{ed} ({clean_cap})" if clean_cap else ed,
                })

        # Fallback: scan for any DDTPPA_xxxxxx.zip
        all_editions = sorted(set(re.findall(r"DDTPPA_(\d{6})\.zip", html)))
        for ed in all_editions:
            if ed not in seen:
                seen.add(ed)
                results.append({
                    "edition": ed,
                    "date_range": "",
                    "label": ed,
                })
    except Exception:
        pass

    if not results:
        results = [
            {
                "edition": "261029",
                "date_range": "Oct 29 2026 – Nov 26 2026",
                "label": "261029 (Oct 29 2026 – Nov 26 2026)",
            },
            {
                "edition": "261001",
                "date_range": "Sep 03 2026 – Oct 29 2026",
                "label": "261001 (Sep 03 2026 – Oct 29 2026)",
            },
        ]

    # Sort descending by edition code so the latest edition is first
    results.sort(key=lambda d: d["edition"], reverse=True)
    return results


def fetch_available_editions(timeout: float = 8.0) -> List[str]:
    """
    Scrape official FAA d-TPP website to detect available cycle edition codes
    (e.g. ['261029', '261001']). Falls back to defaults on error.
    """
    meta_list = fetch_available_editions_with_metadata(timeout=timeout)
    return [m["edition"] for m in meta_list]


def get_volume_urls(
    edition: str = DEFAULT_EDITION,
    volumes: Optional[List[str]] = None,
) -> Dict[str, str]:
    """Generate mapping of volume codes to FAA download URLs."""
    vols = volumes or DEFAULT_VOLUMES
    return {
        f"DDTPP{v}": f"{FAA_BASE_URL}/DDTPP{v}_{edition}.zip"
        for v in vols
    }


def download_file(
    url: str,
    dest_path: Path,
    volume_name: str,
    volume_idx: int,
    total_vols: int,
    progress_callback: Optional[Callable[[DownloadProgress], None]] = None,
    chunk_size: int = 1024 * 1024,  # 1 MB chunk
    controller: Optional[PipelineController] = None,
) -> int:
    """
    Download a single file from URL to dest_path with live chunk progress updates.
    Returns total bytes downloaded.
    """
    ctx = get_ssl_context()
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
    )

    t_start = time.time()
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dest_path.with_name(f"{dest_path.name}.part")

    if progress_callback:
        progress_callback(
            DownloadProgress(
                stage="connecting",
                volume=volume_name,
                volume_index=volume_idx,
                total_volumes=total_vols,
                bytes_downloaded=0,
                total_bytes=0,
                speed_bps=0.0,
                elapsed_seconds=0.0,
                eta_seconds=0.0,
                message=f"Connecting to {url} ...",
            )
        )

    with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
        total_size = int(resp.headers.get("Content-Length", 0))
        downloaded = 0
        last_cb_time = 0.0

        with open(temp_path, "wb") as f_out:
            while True:
                if controller and not controller.check_point():
                    if temp_path.exists():
                        try:
                            temp_path.unlink()
                        except Exception:
                            pass
                    return 0

                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                f_out.write(chunk)
                downloaded += len(chunk)

                now = time.time()
                elapsed = max(0.001, now - t_start)
                speed = downloaded / elapsed
                eta = (total_size - downloaded) / speed if (total_size > downloaded and speed > 0) else 0.0

                if progress_callback and (now - last_cb_time >= 0.2 or downloaded == total_size):
                    last_cb_time = now
                    progress_callback(
                        DownloadProgress(
                            stage="downloading",
                            volume=volume_name,
                            volume_index=volume_idx,
                            total_volumes=total_vols,
                            bytes_downloaded=downloaded,
                            total_bytes=total_size,
                            speed_bps=speed,
                            elapsed_seconds=elapsed,
                            eta_seconds=eta,
                            message=f"Downloading {volume_name} ({downloaded / 1024 / 1024:.1f} MB / {total_size / 1024 / 1024:.1f} MB)",
                        )
                    )

    if temp_path.exists():
        temp_path.replace(dest_path)
    return downloaded


def extract_volume_zip(
    zip_path: Path,
    target_extract_dir: Path,
    volume_name: str,
    volume_idx: int,
    total_vols: int,
    progress_callback: Optional[Callable[[DownloadProgress], None]] = None,
    controller: Optional[PipelineController] = None,
) -> int:
    """Extract a volume zip into target_extract_dir with progress reporting."""
    target_extract_dir.mkdir(parents=True, exist_ok=True)
    t_start = time.time()

    with zipfile.ZipFile(zip_path, "r") as zf:
        members = zf.infolist()
        total_files = len(members)
        last_cb_time = 0.0

        for idx, member in enumerate(members):
            if controller and not controller.check_point():
                return idx

            zf.extract(member, target_extract_dir)

            now = time.time()
            if progress_callback and (now - last_cb_time >= 0.25 or idx + 1 == total_files):
                last_cb_time = now
                elapsed = max(0.001, now - t_start)
                speed = (idx + 1) / elapsed
                eta = (total_files - (idx + 1)) / speed if speed > 0 else 0.0
                progress_callback(
                    DownloadProgress(
                        stage="extracting",
                        volume=volume_name,
                        volume_index=volume_idx,
                        total_volumes=total_vols,
                        bytes_downloaded=idx + 1,
                        total_bytes=total_files,
                        speed_bps=speed,
                        elapsed_seconds=elapsed,
                        eta_seconds=eta,
                        message=f"Extracting {volume_name}: {idx + 1}/{total_files} files ({member.filename})",
                    )
                )

    return len(members)


def list_installed_editions(target_dir: Path | str) -> List[str]:
    """
    Scan `target_dir` for complete installed FAA d-TPP editions (`DDTPPE_<edition>/d-TPP_Metafile.xml`)
    and return them sorted newest-first.
    """
    root = Path(target_dir)
    if not root.is_dir():
        return []
    editions: List[str] = []
    for child in root.iterdir():
        if child.is_dir():
            m = re.match(r"^DDTPPE_(\d{6})$", child.name)
            if m and (child / "d-TPP_Metafile.xml").is_file():
                editions.append(m.group(1))
    return sorted(set(editions), reverse=True)


def is_edition_downloaded(
    target_dir: Path | str,
    edition: str,
    volumes: Optional[List[str]] = None,
) -> bool:
    """
    Return True if all requested FAA d-TPP volume directories for `edition` exist
    and are non-empty (and DDTPPE includes `d-TPP_Metafile.xml`).
    """
    root = Path(target_dir)
    if not root.is_dir():
        return False
    vols = [v.upper() for v in (volumes or DEFAULT_VOLUMES)]
    for v in vols:
        vol_dir = root / f"DDTPP{v}_{edition}"
        if not vol_dir.is_dir() or not any(vol_dir.iterdir()):
            return False
        if v == "E" and not (vol_dir / "d-TPP_Metafile.xml").is_file():
            return False
    return True


def prune_old_editions(target_dir: Path | str, keep_edition: str) -> List[str]:
    """
    Remove superseded `DDTPP<vol>_<edition>` directories and stale `.zip`/`.part` files
    whose edition != `keep_edition`. Returns sorted names of removed entries.
    """
    root = Path(target_dir)
    if not root.is_dir():
        return []
    removed: List[str] = []
    for entry in root.iterdir():
        m_dir = re.match(r"^DDTPP[A-E]_(\d{6})$", entry.name)
        if m_dir and entry.is_dir() and m_dir.group(1) != keep_edition:
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
            continue
        m_zip = re.match(r"^DDTPP[A-E]_(\d{6})\.zip(?:\.part)?$", entry.name)
        if m_zip and entry.is_file() and m_zip.group(1) != keep_edition:
            try:
                entry.unlink()
                removed.append(entry.name)
            except Exception:
                pass
    return sorted(removed)


def download_and_extract_faa_volumes(
    edition: str = DEFAULT_EDITION,
    target_dir: Path = Path("/Users/GFahmy/Documents/RV-7/Software/sv_software/FAA_pdf_data"),
    volumes: Optional[List[str]] = None,
    delete_zips_after_extract: bool = True,
    progress_callback: Optional[Callable[[DownloadProgress], None]] = None,
    controller: Optional[PipelineController] = None,
    skip_if_exists: bool = False,
    prune_old: bool = False,
) -> Dict[str, object]:
    """
    Main orchestration routine to download and extract FAA d-TPP volumes:
    1. Optionally skips download when `edition` is already completely extracted on disk (`skip_if_exists=True`)
    2. Downloads DDTPPA..E zip files into target_dir
    3. Extracts each into target_dir / f"DDTPP{v}_{edition}"
    4. Removes temporary zips if delete_zips_after_extract is True
    5. Identifies the primary d-TPP_Metafile.xml in DDTPPE and optionally prunes older cycles (`prune_old=True`)
    """
    t_total_start = time.time()
    vols = [v.upper() for v in (volumes or DEFAULT_VOLUMES)]
    urls = get_volume_urls(edition, vols)
    total_vols = len(vols)
    extracted_dirs: Dict[str, Path] = {}
    total_bytes = 0

    target_dir = Path(target_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    if skip_if_exists and is_edition_downloaded(target_dir, edition, vols):
        xml_path = target_dir / f"DDTPPE_{edition}" / "d-TPP_Metafile.xml"
        pruned = prune_old_editions(target_dir, edition) if prune_old else []
        if progress_callback:
            progress_callback(
                DownloadProgress(
                    stage="complete",
                    volume="ALL",
                    volume_index=total_vols,
                    total_volumes=total_vols,
                    bytes_downloaded=0,
                    total_bytes=0,
                    speed_bps=0.0,
                    elapsed_seconds=0.0,
                    eta_seconds=0.0,
                    message=f"Cycle {edition} is already on server (skipped duplicate download).",
                )
            )
        return {
            "edition": edition,
            "target_dir": target_dir,
            "extracted_dirs": {v_k: target_dir / f"DDTPP{v_k}_{edition}" for v_k in vols},
            "xml_path": xml_path if xml_path.is_file() else None,
            "total_bytes": 0,
            "elapsed_seconds": 0.0,
            "volumes": vols,
            "skipped": True,
            "pruned": pruned,
            "success": True,
        }

    for idx, vol in enumerate(vols, start=1):
        if controller and not controller.check_point():
            return {
                "success": False,
                "stopped": True,
                "error": "Pipeline stopped by user",
                "extracted_dirs": extracted_dirs,
                "total_bytes": total_bytes,
                "xml_path": None,
            }

        vol_name = f"DDTPP{vol}"
        url = urls[vol_name]
        zip_file = target_dir / f"{vol_name}_{edition}.zip"
        extract_folder = target_dir / f"{vol_name}_{edition}"

        # 1. Download
        bytes_dl = download_file(
            url=url,
            dest_path=zip_file,
            volume_name=vol_name,
            volume_idx=idx,
            total_vols=total_vols,
            progress_callback=progress_callback,
            controller=controller,
        )
        total_bytes += bytes_dl

        if controller and controller.is_stopped:
            return {
                "success": False,
                "stopped": True,
                "error": "Pipeline stopped by user",
                "extracted_dirs": extracted_dirs,
                "total_bytes": total_bytes,
                "xml_path": None,
            }

        # 2. Extract
        extract_volume_zip(
            zip_path=zip_file,
            target_extract_dir=extract_folder,
            volume_name=vol_name,
            volume_idx=idx,
            total_vols=total_vols,
            progress_callback=progress_callback,
            controller=controller,
        )
        extracted_dirs[vol_name] = extract_folder

        if controller and controller.is_stopped:
            return {
                "success": False,
                "stopped": True,
                "error": "Pipeline stopped by user",
                "extracted_dirs": extracted_dirs,
                "total_bytes": total_bytes,
                "xml_path": None,
            }

        # 3. Clean up zip
        if delete_zips_after_extract and zip_file.exists():
            try:
                zip_file.unlink()
            except Exception:
                pass

    total_elapsed = time.time() - t_total_start
    xml_path = extracted_dirs.get("DDTPPE", target_dir / f"DDTPPE_{edition}") / "d-TPP_Metafile.xml"
    pruned: List[str] = []
    if prune_old and xml_path.is_file():
        pruned = prune_old_editions(target_dir, edition)

    if progress_callback:
        progress_callback(
            DownloadProgress(
                stage="complete",
                volume="ALL",
                volume_index=total_vols,
                total_volumes=total_vols,
                bytes_downloaded=total_bytes,
                total_bytes=total_bytes,
                speed_bps=total_bytes / max(0.001, total_elapsed),
                elapsed_seconds=total_elapsed,
                eta_seconds=0.0,
                message=f"Successfully downloaded and extracted {total_vols} FAA volumes!",
            )
        )

    return {
        "edition": edition,
        "target_dir": target_dir,
        "extracted_dirs": extracted_dirs,
        "xml_path": xml_path if xml_path.is_file() else None,
        "total_bytes": total_bytes,
        "elapsed_seconds": total_elapsed,
        "volumes": vols,
        "skipped": False,
        "pruned": pruned,
        "success": True,
    }
