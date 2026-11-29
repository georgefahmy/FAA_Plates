"""
API integration tests for the FastAPI web service (`web_app.py`).
"""

import io
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import web_app
from enhancer.sample_plate import create_sample_faa_plate


@pytest.fixture
def client():
    with TestClient(web_app.app) as c:
        yield c


def test_static_ui_and_health(client: TestClient):
    resp_home = client.get("/")
    assert resp_home.status_code == 200
    assert "FAA Plate Enhancer" in resp_home.text
    assert 'href="style.css?v=' in resp_home.text
    assert 'src="app.js?v=' in resp_home.text

    resp_css = client.get("/style.css")
    assert resp_css.status_code == 200
    assert "--bg-app" in resp_css.text

    resp_js = client.get("/app.js")
    assert resp_js.status_code == 200
    assert "bootstrapWebMode" in resp_js.text

    resp_health = client.get("/api/health")
    assert resp_health.status_code == 200
    data = resp_health.json()
    assert data["status"] == "ok"
    assert "catalog_available" in data
    assert "airports" in data


def test_init_endpoint_with_mocked_external_metadata(client: TestClient):
    with (
        patch("web_app._get_cached_editions", return_value=[{"edition": "261029", "label": "261029"}]),
        patch("web_app._get_cached_dynon_dbs", return_value=[]),
    ):
        resp = client.get("/api/init")
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "web"
    assert "artifacts" in data
    assert "pipeline" in data
    assert data["available_editions"] == [{"edition": "261029", "label": "261029"}]


def test_path_traversal_protection(client: TestClient):
    resp_render = client.post(
        "/api/render",
        json={"pdf_path": "/etc/passwd", "view_mode": "original"},
    )
    assert resp_render.status_code == 400

    resp_export = client.post(
        "/api/export",
        json={"pdf_path": "/etc/passwd", "format_type": "png"},
    )
    assert resp_export.status_code == 400

    resp_duc = client.get("/api/artifacts/duc/..%2F..%2Fetc%2Fpasswd")
    assert resp_duc.status_code in (400, 404)

    resp_duc_bad_ext = client.get("/api/artifacts/duc/secret.txt")
    assert resp_duc_bad_ext.status_code == 400


def test_upload_render_and_export_png_and_pdf(client: TestClient):
    sample_img = create_sample_faa_plate()
    buf = io.BytesIO()
    sample_img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    resp_up = client.post(
        "/api/upload",
        files={"file": ("sample_plate.png", png_bytes, "image/png")},
        data={"view_mode": "original"},
    )
    assert resp_up.status_code == 200
    up_data = resp_up.json()
    assert up_data["success"] is True
    upload_id = up_data["upload_id"]
    assert up_data["original_image"].startswith("data:image/png;base64,")

    # Render enhanced view on uploaded plate (mock OCR engine if tesseract missing in minimal env)
    resp_ren = client.post(
        "/api/render",
        json={
            "upload_id": upload_id,
            "colors": ["CYAN", "MAGENTA", "AMBER", "RED"],
            "view_mode": "enhanced",
        },
    )
    assert resp_ren.status_code == 200
    ren_data = resp_ren.json()
    assert ren_data["success"] is True
    assert ren_data["enhanced_image"].startswith("data:image/png;base64,")

    # Export as PNG
    resp_exp_png = client.post(
        "/api/export",
        json={"upload_id": upload_id, "format_type": "png"},
    )
    assert resp_exp_png.status_code == 200
    assert resp_exp_png.headers["content-type"].startswith("image/png")
    assert resp_exp_png.content[:8] == b"\x89PNG\r\n\x1a\n"

    # Export as PDF
    resp_exp_pdf = client.post(
        "/api/export",
        json={"upload_id": upload_id, "format_type": "pdf"},
    )
    assert resp_exp_pdf.status_code == 200
    assert resp_exp_pdf.headers["content-type"].startswith("application/pdf")
    assert resp_exp_pdf.content[:5] == b"%PDF-"


def test_pipeline_status_and_artifacts(client: TestClient):
    resp_status = client.get("/api/pipeline/status")
    assert resp_status.status_code == 200
    s_data = resp_status.json()
    assert s_data["running"] is False
    assert "catalog" in s_data
    assert "artifacts" in s_data

    resp_art = client.get("/api/artifacts")
    assert resp_art.status_code == 200
    a_data = resp_art.json()
    assert "duc_files" in a_data
    assert "chartdata" in a_data
    assert "installed_editions" in a_data


def test_admin_rbac_enforcement(client: TestClient, monkeypatch):
    monkeypatch.setenv("ENFORCE_ADMIN_AUTH", "true")
    monkeypatch.setenv("ADMIN_EMAILS", "geofahm@gmail.com")

    with (
        patch("web_app._get_cached_editions", return_value=[]),
        patch("web_app._get_cached_dynon_dbs", return_value=[]),
    ):
        # 1. Missing CF header -> non-admin, writes blocked with 403
        r_init_anon = client.get("/api/init")
        assert r_init_anon.status_code == 200
        assert r_init_anon.json()["is_admin"] is False

        r_start_anon = client.post(
            "/api/pipeline/start",
            json={"action": "download_only", "edition": "261126"},
        )
        assert r_start_anon.status_code == 403

        r_nav_anon = client.post(
            "/api/dynon-nav/download",
            json={
                "url": "https://dynonavionics.com/downloads/FAA_av2612_ob2607.duc",
                "filename": "FAA_av2612_ob2607.duc",
            },
        )
        assert r_nav_anon.status_code == 403

        # 2. Non-admin email -> reads/artifacts still 200, writes blocked with 403
        non_admin_hdr = {"Cf-Access-Authenticated-User-Email": "britneyfahmy@gmail.com"}
        r_init_user = client.get("/api/init", headers=non_admin_hdr)
        assert r_init_user.status_code == 200
        assert r_init_user.json()["is_admin"] is False

        r_art_user = client.get("/api/artifacts", headers=non_admin_hdr)
        assert r_art_user.status_code == 200

        r_start_user = client.post(
            "/api/pipeline/start",
            headers=non_admin_hdr,
            json={"action": "download_only", "edition": "261126"},
        )
        assert r_start_user.status_code == 403

        # 3. Admin email -> allowed (not 403)
        admin_hdr = {"Cf-Access-Authenticated-User-Email": "Geofahm@gmail.com"}
        r_init_admin = client.get("/api/init", headers=admin_hdr)
        assert r_init_admin.status_code == 200
        assert r_init_admin.json()["is_admin"] is True

        r_pause_admin = client.post("/api/pipeline/pause", headers=admin_hdr)
        assert r_pause_admin.status_code == 200


def test_chartdata_workers_cap_and_init_field(client: TestClient, monkeypatch):
    monkeypatch.setenv("CHARTDATA_MAX_WORKERS", "2")
    assert web_app._get_chartdata_workers() == 2

    # Even if configured higher than cpu_count, strictly stays capped below total CPUs
    monkeypatch.setenv("CHARTDATA_MAX_WORKERS", "999")
    capped = web_app._get_chartdata_workers()
    assert 1 <= capped <= max(1, (os.cpu_count() or 2) - 1)

    with (
        patch("web_app._get_cached_editions", return_value=[]),
        patch("web_app._get_cached_dynon_dbs", return_value=[]),
    ):
        resp = client.get("/api/init")
    assert resp.status_code == 200
    assert resp.json()["chartdata_workers"] == capped


def test_mp_pipeline_controller_pause_resume_stop():
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    pause_ev = ctx.Event()
    stop_ev = ctx.Event()
    ctrl = web_app._MPPipelineController(pause_ev, stop_ev)

    assert ctrl.check_point() is True
    assert ctrl.is_paused is False
    assert ctrl.is_stopped is False

    ctrl.pause()
    assert ctrl.is_paused is True
    ctrl.resume()
    assert ctrl.is_paused is False
    assert ctrl.check_point() is True

    ctrl.pause()
    ctrl.stop()
    assert ctrl.is_stopped is True
    assert ctrl.is_paused is False
    assert ctrl.check_point() is False


def test_browsing_endpoints_responsive_while_pipeline_running(client: TestClient):
    with web_app._pipeline_lock:
        prev_running = web_app._pipeline_state["running"]
        web_app._pipeline_state["running"] = True
    try:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "ok"

        r_airports = client.get("/api/airports?q=E16")
        assert r_airports.status_code == 200
        assert isinstance(r_airports.json(), list)
    finally:
        with web_app._pipeline_lock:
            web_app._pipeline_state["running"] = prev_running
