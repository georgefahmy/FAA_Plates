"""
API integration tests for the FastAPI web service (`web_app.py`) and auth layer (`web_auth.py`).
"""

import io
import os
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import web_app
import web_auth
from enhancer.sample_plate import create_sample_faa_plate


@pytest.fixture(autouse=True)
def isolated_web_data(tmp_path, monkeypatch):
    data_dir = tmp_path / "web_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PLATES_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PLATES_SECRET_KEY", "test-secret-key-0123456789abcdef")
    monkeypatch.setenv("DISABLE_RATE_LIMIT", "true")
    web_auth.reset_rate_limits()
    yield data_dir
    web_auth.reset_rate_limits()


@pytest.fixture
def client():
    with TestClient(web_app.app) as c:
        yield c


def _register_user(
    client: TestClient,
    email: str = "pilot@example.com",
    password: str = "IFRPlate!2026",
    display_name: str = "Test Pilot",
    home_airport: str = "E16",
):
    return client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": password,
            "displayName": display_name,
            "homeAirport": home_airport,
            "rememberMe": True,
            "termsAccepted": True,
        },
    )


def test_static_ui_health_and_security_headers(client: TestClient):
    resp_home = client.get("/")
    assert resp_home.status_code == 200
    assert "FAA Plate Enhancer" in resp_home.text
    assert 'href="style.css?v=' in resp_home.text
    assert 'src="app.js?v=' in resp_home.text
    assert web_auth.APP_VERSION in resp_home.text
    assert resp_home.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp_home.headers.get("X-Frame-Options") == "SAMEORIGIN"
    assert resp_home.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"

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
    assert data["service"] == "faa-plate-enhancer"
    assert data["version"] == web_auth.APP_VERSION
    assert "catalog_available" in data
    assert "airports" in data


def test_legal_and_site_routes(client: TestClient):
    for path in ("/terms", "/terms-of-service"):
        r = client.get(path)
        assert r.status_code == 200
        assert "Terms of Service" in r.text
        assert "NOT FOR PRIMARY IFR NAVIGATION" in r.text
        assert web_auth.TERMS_VERSION in r.text

    for path in ("/privacy", "/privacy-policy"):
        r = client.get(path)
        assert r.status_code == 200
        assert "Privacy Policy" in r.text
        assert "Privacy at a Glance" in r.text
        assert web_auth.PRIVACY_VERSION in r.text

    r_robots = client.get("/robots.txt")
    assert r_robots.status_code == 200
    assert "Disallow: /api/" in r_robots.text
    assert "Sitemap:" in r_robots.text

    r_sitemap = client.get("/sitemap.xml")
    assert r_sitemap.status_code == 200
    assert "/terms" in r_sitemap.text
    assert "/privacy" in r_sitemap.text

    r_fav = client.get("/favicon.ico")
    assert r_fav.status_code == 200
    assert r_fav.headers["content-type"].startswith("image/png")


def test_init_endpoint_with_mocked_external_metadata(client: TestClient):
    with (
        patch("web_app._get_cached_editions", return_value=[{"edition": "261029", "label": "261029"}]),
        patch("web_app._get_cached_dynon_dbs", return_value=[]),
    ):
        resp = client.get("/api/init")
    assert resp.status_code == 200
    data = resp.json()
    assert data["mode"] == "web"
    assert data["app_version"] == web_auth.APP_VERSION
    assert data["authenticated"] is False
    assert data["can_download"] is False
    assert data["user"] is None
    assert "artifacts" in data
    assert "pipeline" in data
    assert data["available_editions"] == [{"edition": "261029", "label": "261029"}]


def test_auth_lifecycle_profile_password_feedback_and_delete(client: TestClient):
    # Initial status is unauthenticated
    r_status = client.get("/api/auth/status")
    assert r_status.status_code == 200
    assert r_status.json()["authenticated"] is False
    assert r_status.json()["authRequired"] is True

    # Validation checks on register
    r_bad_email = client.post(
        "/api/auth/register",
        json={"email": "not-an-email", "password": "IFRPlate!2026", "termsAccepted": True},
    )
    assert r_bad_email.status_code == 400

    r_weak_pw = client.post(
        "/api/auth/register",
        json={"email": "pilot@example.com", "password": "weak", "termsAccepted": True},
    )
    assert r_weak_pw.status_code == 400

    r_no_terms = client.post(
        "/api/auth/register",
        json={"email": "pilot@example.com", "password": "IFRPlate!2026", "termsAccepted": False},
    )
    assert r_no_terms.status_code == 400

    # Successful registration sets signed cookie
    r_reg = _register_user(client)
    assert r_reg.status_code == 201
    reg_data = r_reg.json()
    assert reg_data["ok"] is True
    assert reg_data["authenticated"] is True
    assert reg_data["user"]["email"] == "pilot@example.com"
    assert reg_data["user"]["homeAirport"] == "E16"
    assert web_auth.SESSION_COOKIE_NAME in client.cookies

    # Duplicate email rejected with 409
    r_dup = _register_user(client)
    assert r_dup.status_code == 409

    # /api/auth/me reflects authenticated user
    r_me = client.get("/api/auth/me")
    assert r_me.status_code == 200
    assert r_me.json()["authenticated"] is True
    assert r_me.json()["user"]["displayName"] == "Test Pilot"

    # Profile GET & PATCH
    r_prof = client.get("/api/account/profile")
    assert r_prof.status_code == 200
    assert r_prof.json()["stats"]["downloadCount"] == 0

    r_patch = client.patch(
        "/api/account/profile",
        json={"displayName": "Captain Pilot", "homeAirport": "ksjc"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["user"]["displayName"] == "Captain Pilot"
    assert r_patch.json()["user"]["homeAirport"] == "KSJC"

    # Feedback submission
    r_fb = client.post(
        "/api/feedback",
        json={"category": "feature", "message": "Love the 4-color tactical highlights!"},
    )
    assert r_fb.status_code == 201
    assert r_fb.json()["ok"] is True

    # Password change
    r_pw_bad = client.post(
        "/api/account/password",
        json={"currentPassword": "WrongPassword!1", "newPassword": "NewIFRPlate!2027"},
    )
    assert r_pw_bad.status_code == 401

    r_pw_ok = client.post(
        "/api/account/password",
        json={"currentPassword": "IFRPlate!2026", "newPassword": "NewIFRPlate!2027"},
    )
    assert r_pw_ok.status_code == 200

    # Logout clears session
    r_logout = client.post("/api/auth/logout")
    assert r_logout.status_code == 200
    assert r_logout.json()["authenticated"] is False
    assert client.get("/api/auth/me").json()["authenticated"] is False

    # Old password fails, new password succeeds
    r_login_old = client.post(
        "/api/auth/login",
        json={"email": "pilot@example.com", "password": "IFRPlate!2026"},
    )
    assert r_login_old.status_code == 401

    r_login_new = client.post(
        "/api/auth/login",
        json={"email": "pilot@example.com", "password": "NewIFRPlate!2027"},
    )
    assert r_login_new.status_code == 200
    assert r_login_new.json()["authenticated"] is True

    # Delete account requires DELETE confirmation and password
    r_del_bad = client.request(
        "DELETE",
        "/api/account",
        json={"confirm": "NOPE", "currentPassword": "NewIFRPlate!2027"},
    )
    assert r_del_bad.status_code == 400

    r_del_ok = client.request(
        "DELETE",
        "/api/account",
        json={"confirm": "DELETE", "currentPassword": "NewIFRPlate!2027"},
    )
    assert r_del_ok.status_code == 200
    assert r_del_ok.json()["authenticated"] is False

    # Deleted account can no longer log in
    r_login_after = client.post(
        "/api/auth/login",
        json={"email": "pilot@example.com", "password": "NewIFRPlate!2027"},
    )
    assert r_login_after.status_code == 401


def test_path_traversal_protection(client: TestClient, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "adminpilot@example.com")
    resp_render = client.post(
        "/api/render",
        json={"pdf_path": "/etc/passwd", "view_mode": "original"},
    )
    assert resp_render.status_code == 400

    # Unauthenticated export & duc requests are blocked with 401 first
    resp_export_anon = client.post(
        "/api/export",
        json={"pdf_path": "/etc/passwd", "format_type": "png"},
    )
    assert resp_export_anon.status_code == 401

    resp_duc_anon = client.get("/api/artifacts/duc/secret.txt")
    assert resp_duc_anon.status_code == 401

    # Non-admin user gets 403 on .duc path
    assert _register_user(client, email="regular@example.com").status_code == 201
    assert client.get("/api/artifacts/duc/secret.txt").status_code == 403
    client.post("/api/auth/logout")

    # Authenticated admin path traversal attempts still return 400 / 404
    assert _register_user(client, email="adminpilot@example.com").status_code == 201

    resp_export = client.post(
        "/api/export",
        json={"pdf_path": "/etc/passwd", "format_type": "png"},
    )
    assert resp_export.status_code == 400

    resp_duc = client.get("/api/artifacts/duc/..%2F..%2Fetc%2Fpasswd")
    assert resp_duc.status_code in (400, 404)

    resp_duc_bad_ext = client.get("/api/artifacts/duc/secret.txt")
    assert resp_duc_bad_ext.status_code == 400


def test_upload_preview_and_authenticated_export_png_and_pdf(client: TestClient):
    sample_img = create_sample_faa_plate()
    buf = io.BytesIO()
    sample_img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    # Guest can upload & preview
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

    # Guest export is gated (401)
    resp_exp_anon = client.post(
        "/api/export",
        json={"upload_id": upload_id, "format_type": "png"},
    )
    assert resp_exp_anon.status_code == 401

    # Sign in and export PNG & PDF
    assert _register_user(client, email="exporter@example.com").status_code == 201

    resp_exp_png = client.post(
        "/api/export",
        json={"upload_id": upload_id, "format_type": "png"},
    )
    assert resp_exp_png.status_code == 200
    assert resp_exp_png.headers["content-type"].startswith("image/png")
    assert resp_exp_png.content[:8] == b"\x89PNG\r\n\x1a\n"

    resp_exp_pdf = client.post(
        "/api/export",
        json={"upload_id": upload_id, "format_type": "pdf"},
    )
    assert resp_exp_pdf.status_code == 200
    assert resp_exp_pdf.headers["content-type"].startswith("application/pdf")
    assert resp_exp_pdf.content[:5] == b"%PDF-"

    prof = client.get("/api/account/profile")
    assert prof.status_code == 200
    assert prof.json()["stats"]["downloadCount"] == 2


def test_package_downloads_require_admin_authentication(client: TestClient, tmp_path, monkeypatch):
    monkeypatch.setenv("ENFORCE_ADMIN_AUTH", "true")
    monkeypatch.setenv("ADMIN_EMAILS", "adminpilot@example.com")

    fake_out = tmp_path / "ChartData"
    plates_dir = fake_out / "Plates"
    plates_dir.mkdir(parents=True, exist_ok=True)
    (plates_dir / "Plates.sqlite").write_bytes(b"sqlite-placeholder")
    (plates_dir / "sample.png").write_bytes(b"png-placeholder")

    fake_nav = tmp_path / "NavData"
    fake_nav.mkdir(parents=True, exist_ok=True)
    (fake_nav / "FAA_av2612.duc").write_bytes(b"duc-payload")

    fake_cache = tmp_path / "cache"
    fake_cache.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(web_app, "DEFAULT_OUTPUT_DIR", fake_out)
    monkeypatch.setattr(web_app, "DEFAULT_DYNON_NAV_DIR", fake_nav)
    monkeypatch.setattr(web_app, "CACHE_DIR", fake_cache)

    # Unauthenticated blocked with 401
    assert client.get("/api/artifacts/chartdata.zip").status_code == 401
    assert client.get("/api/artifacts/duc/FAA_av2612.duc").status_code == 401

    # Signed-in non-admin user blocked with 403 from Dynon packages & status, but can export single plate
    assert _register_user(client, email="pkguser@example.com").status_code == 201
    assert client.get("/api/artifacts/chartdata.zip").status_code == 403
    assert client.get("/api/artifacts/duc/FAA_av2612.duc").status_code == 403
    assert client.get("/api/artifacts").status_code == 403
    assert client.get("/api/pipeline/status").status_code == 403

    sample_img = create_sample_faa_plate()
    buf = io.BytesIO()
    sample_img.save(buf, format="PNG")
    up = client.post(
        "/api/upload",
        files={"file": ("single_plate.png", buf.getvalue(), "image/png")},
        data={"view_mode": "original"},
    )
    assert up.status_code == 200
    exp = client.post(
        "/api/export",
        json={"upload_id": up.json()["upload_id"], "format_type": "png"},
    )
    assert exp.status_code == 200
    client.post("/api/auth/logout")

    # Signed-in admin allowed & recorded
    assert _register_user(client, email="adminpilot@example.com").status_code == 201

    r_zip = client.get("/api/artifacts/chartdata.zip")
    assert r_zip.status_code == 200
    assert r_zip.headers["content-type"].startswith("application/zip")
    with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
        names = set(zf.namelist())
        assert "ChartData/Plates/Plates.sqlite" in names
        assert "ChartData/Plates/sample.png" in names

    r_duc = client.get("/api/artifacts/duc/FAA_av2612.duc")
    assert r_duc.status_code == 200
    assert r_duc.content == b"duc-payload"

    prof = client.get("/api/account/profile")
    assert prof.status_code == 200
    assert prof.json()["stats"]["downloadCount"] == 2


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
    monkeypatch.setenv("ADMIN_EMAILS", "adminpilot@example.com")

    with (
        patch("web_app._get_cached_editions", return_value=[]),
        patch("web_app._get_cached_dynon_dbs", return_value=[]),
    ):
        # 1. Missing CF header & no session -> non-admin, init hides package metadata, writes & artifacts blocked with 403
        r_init_anon = client.get("/api/init")
        assert r_init_anon.status_code == 200
        assert r_init_anon.json()["is_admin"] is False
        assert r_init_anon.json()["artifacts"] == {}
        assert r_init_anon.json()["available_editions"] == []

        assert client.get("/api/artifacts").status_code == 403
        assert client.get("/api/pipeline/status").status_code == 403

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

        # 2. Non-admin CF header -> init hides package metadata, artifacts/status/writes blocked with 403
        non_admin_hdr = {"Cf-Access-Authenticated-User-Email": "guestpilot@example.com"}
        r_init_user = client.get("/api/init", headers=non_admin_hdr)
        assert r_init_user.status_code == 200
        assert r_init_user.json()["is_admin"] is False
        assert r_init_user.json()["artifacts"] == {}

        r_art_user = client.get("/api/artifacts", headers=non_admin_hdr)
        assert r_art_user.status_code == 403

        r_status_user = client.get("/api/pipeline/status", headers=non_admin_hdr)
        assert r_status_user.status_code == 403

        r_start_user = client.post(
            "/api/pipeline/start",
            headers=non_admin_hdr,
            json={"action": "download_only", "edition": "261126"},
        )
        assert r_start_user.status_code == 403

        # 3. Admin CF header -> allowed
        admin_hdr = {"Cf-Access-Authenticated-User-Email": "AdminPilot@example.com"}
        r_init_admin = client.get("/api/init", headers=admin_hdr)
        assert r_init_admin.status_code == 200
        assert r_init_admin.json()["is_admin"] is True
        assert "chartdata" in r_init_admin.json()["artifacts"]

        assert client.get("/api/artifacts", headers=admin_hdr).status_code == 200
        assert client.get("/api/pipeline/status", headers=admin_hdr).status_code == 200

        r_pause_admin = client.post("/api/pipeline/pause", headers=admin_hdr)
        assert r_pause_admin.status_code == 200

        # 4. Session-based non-admin -> 403 on admin endpoints & package downloads
        assert _register_user(client, email="regular@example.com").status_code == 201
        assert client.get("/api/init").json()["is_admin"] is False
        assert client.get("/api/init").json()["artifacts"] == {}
        assert client.get("/api/artifacts").status_code == 403
        assert client.get("/api/pipeline/status").status_code == 403
        assert client.post("/api/pipeline/pause").status_code == 403
        client.post("/api/auth/logout")

        # 5. Session-based admin -> allowed
        r_reg_admin = _register_user(client, email="adminpilot@example.com")
        assert r_reg_admin.status_code == 201
        assert r_reg_admin.json()["is_admin"] is True
        assert client.get("/api/init").json()["is_admin"] is True
        assert "chartdata" in client.get("/api/init").json()["artifacts"]
        assert client.get("/api/artifacts").status_code == 200
        assert client.get("/api/pipeline/status").status_code == 200
        assert client.post("/api/pipeline/pause").status_code == 200


def test_login_rate_limiting(client: TestClient, monkeypatch):
    monkeypatch.setenv("DISABLE_RATE_LIMIT", "false")
    web_auth.reset_rate_limits()

    for _ in range(15):
        r = client.post(
            "/api/auth/login",
            json={"email": "nobody@example.com", "password": "WrongPassword!1"},
        )
        assert r.status_code == 401

    r_limited = client.post(
        "/api/auth/login",
        json={"email": "nobody@example.com", "password": "WrongPassword!1"},
    )
    assert r_limited.status_code == 429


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


def test_shared_drive_sync_endpoint_and_artifacts(client: TestClient, tmp_path, monkeypatch):
    monkeypatch.setenv("ENFORCE_ADMIN_AUTH", "true")
    monkeypatch.setenv("ADMIN_EMAILS", "adminpilot@example.com")

    fake_out = tmp_path / "ChartData"
    plates_dir = fake_out / "Plates"
    plates_dir.mkdir(parents=True, exist_ok=True)
    (plates_dir / "Plates.sqlite").write_bytes(b"sqlite-placeholder")
    (plates_dir / "sample.png").write_bytes(b"png-placeholder")

    fake_cache = tmp_path / "cache"
    fake_cache.mkdir(parents=True, exist_ok=True)

    shared_dir = tmp_path / "shared_drive"
    monkeypatch.setenv("CHARTDATA_EXPORT_DIR", str(shared_dir))
    monkeypatch.setenv("CHARTDATA_EXPORT_LABEL", "FahmyCloud")

    monkeypatch.setattr(web_app, "DEFAULT_OUTPUT_DIR", fake_out)
    monkeypatch.setattr(web_app, "CACHE_DIR", fake_cache)

    # Unauthenticated -> 401
    assert client.post("/api/artifacts/sync-shared").status_code == 401

    # Non-admin signed-in -> 403
    assert _register_user(client, email="regular@example.com").status_code == 201
    assert client.post("/api/artifacts/sync-shared").status_code == 403
    client.post("/api/auth/logout")

    # Admin signed-in -> 200 and files written to shared_dir
    assert _register_user(client, email="adminpilot@example.com").status_code == 201
    r_sync = client.post("/api/artifacts/sync-shared")
    assert r_sync.status_code == 200
    sync_data = r_sync.json()
    assert sync_data["ok"] is True
    assert sync_data["shared_export"]["synced"] is True
    assert sync_data["shared_export"]["label"] == "FahmyCloud"
    assert (shared_dir / "ChartData.zip").is_file()
    assert (shared_dir / "cycle_info.txt").is_file()

    r_art = client.get("/api/artifacts")
    assert r_art.status_code == 200
    art = r_art.json()
    assert art["shared_export"]["enabled"] is True
    assert art["shared_export"]["synced"] is True
    assert art["shared_export"]["label"] == "FahmyCloud"
    assert art["chartdata"]["zip_ready"] is True
    assert art["chartdata"]["zip_size_bytes"] > 0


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
