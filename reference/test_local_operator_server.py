import io
import json
from pathlib import Path

from local_operator_server import SESSION_COOKIE, create_lan_app
from system import CorelessSystem


def _app(password, page, tmp_path):
    system = CorelessSystem(storage_path=tmp_path / "coreless.img")
    system.boot()
    return create_lan_app(password=password, page_path=page, system=system)


def _request(app, path="/", method="GET", body=b"", cookie=None, origin=None, content_type="application/json"):
    from urllib.parse import urlsplit

    parsed_path = urlsplit(path)
    environ = {
        "PATH_INFO": parsed_path.path or "/",
        "QUERY_STRING": parsed_path.query,
        "REQUEST_METHOD": method,
        "CONTENT_LENGTH": str(len(body)),
        "CONTENT_TYPE": content_type,
        "wsgi.input": io.BytesIO(body),
        "REMOTE_ADDR": "127.0.0.1",
        "HTTP_HOST": "127.0.0.1:8443",
        "HTTP_ORIGIN": origin,
    }
    if cookie:
        environ["HTTP_COOKIE"] = cookie
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    result = b"".join(app(environ, start_response))
    return captured, result


def test_lan_host_serves_display_and_requires_session_for_state(tmp_path):
    page = tmp_path / "operator-display.html"
    page.write_text("<!doctype html><title>LAN operator</title>", encoding="utf-8")
    app = _app("a-strong-test-password-123", page, tmp_path)

    response, body = _request(app)
    assert response["status"] == "200 OK"
    assert b"LAN operator" in body

    response, body = _request(app, "/api/operator/state")
    assert response["status"] == "401 Unauthorized"
    assert json.loads(body)["error"] == "unauthorized"


def test_lan_login_creates_secure_cookie_and_state_is_read_only(tmp_path):
    page = tmp_path / "operator-display.html"
    page.write_text("<!doctype html><title>LAN operator</title>", encoding="utf-8")
    app = _app("a-strong-test-password-123", page, tmp_path)

    response, body = _request(
        app,
        "/api/operator/login",
        method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    assert response["status"] == "200 OK"
    cookie = response["headers"]["Set-Cookie"]
    assert cookie.startswith(SESSION_COOKIE + "=")
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Strict" in cookie
    token = cookie.split(";", 1)[0]

    response, body = _request(app, "/api/operator/state", cookie=token)
    assert response["status"] == "200 OK"
    assert json.loads(body)["protocol_version"] == 1

    response, _ = _request(app, "/api/operator/logout", method="POST", cookie=token, origin="https://127.0.0.1:8443")
    assert response["status"] == "200 OK"
    response, body = _request(app, "/api/operator/state", cookie=token)
    assert response["status"] == "401 Unauthorized"


def test_lan_login_rejects_wrong_password_and_cross_origin(tmp_path):
    page = tmp_path / "operator-display.html"
    page.write_text("display", encoding="utf-8")
    app = _app("a-strong-test-password-123", page, tmp_path)

    response, _ = _request(
        app,
        "/api/operator/login",
        method="POST",
        body=json.dumps({"password": "wrong-password"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    assert response["status"] == "401 Unauthorized"

    response, _ = _request(
        app,
        "/api/operator/login",
        method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://attacker.invalid",
    )
    assert response["status"] == "403 Forbidden"



def test_operator_telemetry_reads_the_injected_machine_instance(tmp_path):
    page = tmp_path / "operator-display.html"
    page.write_text("display", encoding="utf-8")
    system = CorelessSystem(storage_path=tmp_path / "owned-machine.img")
    system.boot()
    calls = []
    original_status = system.status

    def tracked_status():
        calls.append("status")
        return original_status()

    system.status = tracked_status
    app = create_lan_app(
        password="a-strong-test-password-123",
        page_path=page,
        system=system,
    )
    response, _ = _request(
        app,
        "/api/operator/login",
        method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    assert response["status"] == "200 OK"
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]

    response, body = _request(app, "/api/operator/state", cookie=token)
    assert response["status"] == "200 OK"
    assert json.loads(body)["runtime_state"] == "ready"
    assert calls == ["status"]

def test_lan_host_requires_long_password_and_page_exists(tmp_path):
    try:
        create_lan_app(password="too-short", system=None, page_path=tmp_path / "missing.html")
    except ValueError as exc:
        assert "at least 16 characters" in str(exc)
    else:
        raise AssertionError("short operator password should be rejected")

def test_spatial_endpoint_requires_login_and_returns_live_workspace_snapshot(tmp_path):
    from vigil.object_tracking import ObjectObservation, TrackingModality
    from vigil.workspace import SpatialWorkspace
    import json as json_module

    page = tmp_path / "operator-display.html"
    page.write_text("spatial display", encoding="utf-8")
    workspace = SpatialWorkspace()
    manifest = json_module.dumps({
        "schema_version": 1, "model_id": "lab", "revision": "r1",
        "frame_id": "lab/world", "units": "m",
        "features": [
            {"feature_id": "entry", "label": "Entry", "position": [0, 0, 0], "level": "L1"},
            {"feature_id": "bench", "label": "Bench", "position": [8, 4, 0], "level": "L1"},
        ],
    })
    model = workspace.import_blueprint(manifest, activate=True)
    workspace.ingest_object_observations([ObjectObservation(
        "cart-1", "uwb-array", model.model_id, model.revision, model.frame_id,
        __import__("time").monotonic_ns(), (2.0, 1.0, 0.0), 0.2,
        TrackingModality.UWB, "test-calibrated-adapter",
    )])
    app = create_lan_app(
        password="a-strong-test-password-123", page_path=page,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
        spatial_workspace=workspace,
    )

    response, body = _request(app, "/api/vigil/spatial")
    assert response["status"] == "401 Unauthorized"
    assert json.loads(body)["error"] == "unauthorized"

    response, body = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    assert response["status"] == "200 OK"
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]

    response, body = _request(app, "/api/vigil/spatial", cookie=token)
    assert response["status"] == "200 OK"
    spatial = json.loads(body)
    assert spatial["available"] is True
    assert spatial["model"]["model_id"] == "lab"
    assert spatial["objects"][0]["object_id"] == "cart-1"
    assert spatial["objects"][0]["presence_state"] == "TRACKING"
    assert response["headers"]["Cache-Control"] == "no-store"

    response, body = _request(app, "/api/vigil/spatial", method="POST", cookie=token)
    assert response["status"] == "405 Method Not Allowed"
    assert response["headers"]["Allow"] == "GET"


def test_spatial_endpoint_returns_explicit_unconfigured_status(tmp_path):
    page = tmp_path / "operator-display.html"
    page.write_text("spatial display", encoding="utf-8")
    app = _app("a-strong-test-password-123", page, tmp_path)
    response, body = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]
    response, body = _request(app, "/api/vigil/spatial", cookie=token)
    assert response["status"] == "503 Service Unavailable"
    assert json.loads(body)["error"] == "spatial_not_configured"




def test_alert_acknowledgement_requires_auth_and_persists_active_incident(tmp_path):
    import json as json_module
    from vigil.spatial_registry_store import SpatialRegistryStore
    from vigil.workspace import SpatialWorkspace

    page = tmp_path / "operator-display.html"
    page.write_text("spatial display", encoding="utf-8")
    store = SpatialRegistryStore()
    workspace = SpatialWorkspace(registry_store=store)
    workspace.import_blueprint(json_module.dumps({
        "schema_version": 1, "model_id": "lab", "revision": "r1",
        "frame_id": "lab/world", "units": "m",
        "features": [{"feature_id": "entry", "label": "Entry", "position": [0, 0, 0], "level": "L1"}],
    }), activate=True)

    class FailingProvider:
        def read(self):
            raise OSError("camera disconnected")

    workspace.register_sensor_provider("camera-provider", FailingProvider())
    workspace.poll_sensors()
    app = create_lan_app(
        password="a-strong-test-password-123", page_path=page,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
        spatial_workspace=workspace,
    )
    response, body = _request(
        app, "/api/operator/login", method="POST",
        body=json_module.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]

    response, body = _request(
        app, "/api/vigil/alerts/acknowledge", method="POST",
        body=json_module.dumps({"alert_id": "provider:camera-provider:ERROR"}).encode(),
    )
    assert response["status"] == "401 Unauthorized"

    response, body = _request(app, "/api/vigil/spatial", cookie=token)
    spatial = json_module.loads(body)
    alert = next(item for item in spatial["sensor_health_alerts"] if item["provider_id"] == "camera-provider")
    response, body = _request(
        app, "/api/vigil/alerts/acknowledge", method="POST", cookie=token,
        origin="https://127.0.0.1:8443",
        body=json_module.dumps({"alert_id": alert["alert_id"], "acknowledged": True}).encode(),
    )
    assert response["status"] == "200 OK"
    assert json_module.loads(body)["acknowledged"] is True

    response, body = _request(app, "/api/vigil/spatial", cookie=token)
    spatial = json_module.loads(body)
    alert = next(item for item in spatial["sensor_health_alerts"] if item["provider_id"] == "camera-provider")
    assert alert["acknowledged"] is True
    assert alert["acknowledged_by"] == "authenticated_operator"

    response, body = _request(
        app, "/api/vigil/alerts/acknowledge", method="POST", cookie=token,
        origin="https://127.0.0.1:8443",
        body=json_module.dumps({"alert_id": "provider:stale:ERROR"}).encode(),
    )
    assert response["status"] == "409 Conflict"
    store.close()


def test_seafloor_campaign_api_requires_auth_and_merges_then_exports_shared_survey(tmp_path):
    from vigil.seafloor_campaign_store import SeafloorCampaignStore

    page = tmp_path / "operator-display.html"
    page.write_text("survey display", encoding="utf-8")
    survey_store = SeafloorCampaignStore(tmp_path / "campaign.sqlite3")
    app = create_lan_app(
        password="a-strong-test-password-123",
        page_path=page,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
        seafloor_campaign_store=survey_store,
    )
    payload = {
        "schema": "vigil.seafloor-survey",
        "version": 1,
        "report_id": "report-alpha-1",
        "world_seed": "PELAGOS-01",
        "coverage": ["10,11", "10,12"],
        "discoveries": [{
            "id": "PELAGOS-01:entity:10,11", "kind": "SEAMOUNT",
            "x": 0.25, "y": 0.5, "scale": "LOCAL", "seed": "PELAGOS-01",
            "status": "CONFIRMED", "discoveredAt": "2026-10-27T12:00:00Z",
            "depthMeters": 1800,
        }],
    }
    response, body = _request(
        app, "/api/vigil/seafloor-survey", method="POST",
        body=json.dumps(payload).encode(), origin="https://127.0.0.1:8443",
    )
    assert response["status"] == "401 Unauthorized"

    response, body = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]
    response, body = _request(
        app, "/api/vigil/seafloor-survey", method="POST", cookie=token,
        origin="https://127.0.0.1:8443", body=json.dumps(payload).encode(),
    )
    assert response["status"] == "200 OK"
    assert json.loads(body)["discoveries_added"] == 1

    response, body = _request(
        app, "/api/vigil/seafloor-survey?world_seed=PELAGOS-01",
        cookie=token, origin="https://127.0.0.1:8443",
    )
    assert response["status"] == "200 OK"
    merged = json.loads(body)
    assert merged["coverage"] == ["10,11", "10,12"]
    assert merged["discoveries"][0]["status"] == "SONAR INDICATION"

    response, body = _request(
        app, "/api/vigil/seafloor-survey", method="POST", cookie=token,
        origin="https://127.0.0.1:8443", body=json.dumps(payload).encode(),
    )
    assert response["status"] == "200 OK"
    assert json.loads(body)["duplicate_report"] is True

    # Even an authenticated client report containing a claimed discovery must
    # not become trusted evidence for unique historical artifact discovery.
    response, body = _request(
        app, "/api/vigil/historical-artifacts", method="POST", cookie=token,
        origin="https://127.0.0.1:8443",
        body=json.dumps({
            "world_seed": "PELAGOS-01",
            "action": "discover",
            "artifact_id": "PEL-ARCHIVE-EXPEDITION-HANDBOOK",
        }).encode(),
    )
    assert response["status"] == "403 Forbidden"
    assert json.loads(body)["error"] == "discovery_not_authorized"

    survey_store.close()


def test_seafloor_campaign_api_rejects_cross_origin_and_invalid_payload(tmp_path):
    from vigil.seafloor_campaign_store import SeafloorCampaignStore

    page = tmp_path / "operator-display.html"
    page.write_text("survey display", encoding="utf-8")
    survey_store = SeafloorCampaignStore(tmp_path / "campaign.sqlite3")
    app = create_lan_app(
        password="a-strong-test-password-123",
        page_path=page,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
        seafloor_campaign_store=survey_store,
    )
    response, body = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]
    payload = {
        "schema": "vigil.seafloor-survey", "version": 1, "report_id": "bad-report",
        "world_seed": "PELAGOS-01", "coverage": [],
        "discoveries": [{"id": "bad", "kind": "WRECK", "x": 2, "y": 0.5,
                         "scale": "LOCAL", "seed": "PELAGOS-01"}],
    }
    response, _ = _request(
        app, "/api/vigil/seafloor-survey", method="POST", cookie=token,
        origin="https://attacker.invalid", body=json.dumps(payload).encode(),
    )
    assert response["status"] == "403 Forbidden"
    response, body = _request(
        app, "/api/vigil/seafloor-survey", method="POST", cookie=token,
        origin="https://127.0.0.1:8443", body=json.dumps(payload).encode(),
    )
    assert response["status"] == "400 Bad Request"
    survey_store.close()


def test_historical_artifact_inventory_is_persistent_and_session_protected(tmp_path):
    from vigil.historical_artifact_catalog import build_artifact_catalog
    from vigil.historical_artifact_store import HistoricalArtifactStore

    page = tmp_path / "operator-display.html"
    page.write_text("artifact display", encoding="utf-8")
    db = tmp_path / "artifacts.sqlite3"
    store = HistoricalArtifactStore(build_artifact_catalog(), db)
    app = create_lan_app(
        password="a-strong-test-password-123",
        page_path=page,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
        historical_artifact_store=store,
        artifact_unit_action_authorizer=lambda crew_id, unit_id, action: True,
    )

    response, body = _request(app, "/api/vigil/historical-artifacts?world_seed=PELAGOS-01")
    assert response["status"] == "401 Unauthorized"
    assert json.loads(body)["error"] == "unauthorized"

    response, body = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    assert response["status"] == "200 OK"
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]

    response, body = _request(app, "/api/vigil/historical-artifacts?world_seed=PELAGOS-01", cookie=token)
    assert response["status"] == "200 OK"
    payload = json.loads(body)
    assert payload["count"] == 6
    assert all(item["unique"] and not item["respawnable"] for item in payload["artifacts"])
    assert payload["artifacts"][0]["location"] is None
    assert payload["artifacts"][0]["sourceSiteId"] is None
    assert payload["artifacts"][0]["discovered"] is False

    response, body = _request(
        app, "/api/vigil/historical-artifacts", method="POST", cookie=token,
        origin="https://127.0.0.1:8443",
        body=json.dumps({"world_seed": "PELAGOS-01", "action": "discover",
                         "artifact_id": "PEL-ARCHIVE-EXPEDITION-HANDBOOK"}).encode(),
    )
    assert response["status"] == "403 Forbidden"
    assert json.loads(body)["error"] == "discovery_not_authorized"

    response, body = _request(
        app, "/api/vigil/historical-artifacts", method="POST", cookie=token,
        origin="https://127.0.0.1:8443",
        body=json.dumps({"world_seed": "PELAGOS-01", "action": "collect",
                         "artifact_id": "PEL-ARCHIVE-EXPEDITION-HANDBOOK",
                         "unit_id": "UUV-01"}).encode(),
    )
    assert response["status"] == "503 Service Unavailable"
    assert json.loads(body)["error"] == "authoritative_unit_state_unavailable"

    store.close()

def test_historical_artifact_discovery_requires_authoritative_survey_record(tmp_path):
    from vigil.historical_artifact_catalog import build_artifact_catalog
    from vigil.historical_artifact_store import HistoricalArtifactStore

    artifact_id = "PEL-ARCHIVE-EXPEDITION-HANDBOOK"
    # Represents a record produced by trusted simulation/survey processing, not request data.
    verified_survey_records = {("PELAGOS-01", artifact_id, "SITE-ARCHIVE-01")}
    catalog = build_artifact_catalog()
    target = next(item for item in catalog if item["id"] == artifact_id)
    verified_survey_records.add(("PELAGOS-01", artifact_id, target["siteId"]))

    def authorize_discovery(crew_id, world_seed, requested_artifact_id):
        # The callback consults trusted server-side survey results; clients cannot supply site IDs.
        return (world_seed, requested_artifact_id, target["siteId"]) in verified_survey_records

    page = tmp_path / "operator-display.html"
    page.write_text("artifact display", encoding="utf-8")
    store = HistoricalArtifactStore(catalog, tmp_path / "artifacts.sqlite3")
    app = create_lan_app(
        password="a-strong-test-password-123",
        page_path=page,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
        historical_artifact_store=store,
        artifact_discovery_authorizer=authorize_discovery,
    )
    response, _ = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]

    def discover(seed, requested_id):
        return _request(
            app, "/api/vigil/historical-artifacts", method="POST", cookie=token,
            origin="https://127.0.0.1:8443",
            body=json.dumps({"world_seed": seed, "action": "discover",
                             "artifact_id": requested_id}).encode(),
        )

    response, body = discover("PELAGOS-01", "PEL-UNKNOWN-ARTIFACT")
    assert response["status"] == "403 Forbidden"
    assert json.loads(body)["error"] == "discovery_not_authorized"

    response, body = discover("PELAGOS-01", artifact_id)
    assert response["status"] == "200 OK"
    assert json.loads(body)["artifact"]["discovered"] is True
    assert json.loads(body)["artifact"]["location"] == {"x": target["x"], "y": target["y"]}

    response, body = discover("PELAGOS-01", artifact_id)
    assert response["status"] == "200 OK"
    assert len(store.events("PELAGOS-01", artifact_id)) == 1
    store.close()

def test_historical_artifact_discovery_uses_verified_survey_and_authoritative_unit(tmp_path):
    from vigil.historical_artifact_catalog import build_artifact_catalog
    from vigil.historical_artifact_store import HistoricalArtifactStore

    artifact = build_artifact_catalog()[0]
    page = tmp_path / "operator-display.html"
    page.write_text("artifact display", encoding="utf-8")
    store = HistoricalArtifactStore(build_artifact_catalog(), tmp_path / "artifacts.sqlite3")
    verified = {"survey_id": "survey-server-001", "world_seed": "PELAGOS-01",
                "artifact_id": artifact["id"], "site_id": artifact["siteId"],
                "unit_id": "UUV-01", "status": "CONFIRMED", "sensor_status": "accepted"}

    def resolve_unit(unit_id):
        if unit_id != "UUV-01":
            return None
        return {"id": "UUV-01", "crewId": "local-operator-crew", "unitType": "submersible",
                "afloat": True, "x": artifact["x"], "y": artifact["y"]}

    def resolve_survey(crew_id, seed, artifact_id):
        if crew_id != "local-operator-crew":
            return None
        if (seed, artifact_id) != ("PELAGOS-01", artifact["id"]):
            return None
        return verified
    app = create_lan_app(
        password="a-strong-test-password-123",
        page_path=page,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
        historical_artifact_store=store,
        artifact_unit_resolver=resolve_unit,
        artifact_verified_survey_resolver=resolve_survey,
    )
    response, _ = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]
    response, body = _request(
        app, "/api/vigil/historical-artifacts", method="POST", cookie=token,
        origin="https://127.0.0.1:8443",
        body=json.dumps({"world_seed": "PELAGOS-01", "action": "discover",
                         "artifact_id": artifact["id"]}).encode(),
    )
    assert response["status"] == "200 OK"
    assert json.loads(body)["artifact"]["discovered"] is True
    assert len(store.events("PELAGOS-01", artifact["id"])) == 1
    store.close()



def test_sinking_endpoint_drops_all_carried_artifacts_at_server_event_position(tmp_path):
    from vigil.historical_artifact_catalog import build_artifact_catalog
    from vigil.historical_artifact_store import HistoricalArtifactStore

    catalog = build_artifact_catalog()
    page = tmp_path / "operator-display.html"
    page.write_text("artifact display", encoding="utf-8")
    store = HistoricalArtifactStore(catalog, tmp_path / "artifacts.sqlite3")
    from vigil.sinking_event_registry import SinkingEventRegistry
    sinking_registry = SinkingEventRegistry(tmp_path / "sinking.sqlite3")
    sinking_registry.record_from_simulation(
        "PELAGOS-01",
        {"kind": "UNIT_SUNK", "status": "CONFIRMED", "event_id": "sink-event-01",
         "unit_id": "UUV-01", "x": 0.413, "y": 0.627},
        {"id": "UUV-01", "crewId": "local-operator-crew", "unitType": "submersible",
         "afloat": False, "x": 0.413, "y": 0.627},
    )
    app = create_lan_app(
        password="a-strong-test-password-123",
        page_path=page,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
        historical_artifact_store=store,
        artifact_sinking_registry=sinking_registry,
    )
    response, _ = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]
    for artifact in catalog[:2]:
        store.discover("PELAGOS-01", artifact["id"])
        store.collect(
            "PELAGOS-01", artifact["id"], "UUV-01",
            {"id": "UUV-01", "unitType": "submersible", "x": artifact["x"],
             "y": artifact["y"], "afloat": True,
             "lockedArtifactContainer": {"locked": True, "artifactIds": []}},
        )

    response, body = _request(
        app, "/api/vigil/historical-artifacts", method="POST", cookie=token,
        origin="https://127.0.0.1:8443",
        body=json.dumps({"world_seed": "PELAGOS-01", "action": "drop_all_on_sinking",
                         "unit_id": "UUV-01", "sinking_event_id": "sink-event-01",
                         "x": 0.999, "y": 0.001}).encode(),
    )
    assert response["status"] == "200 OK"
    dropped = json.loads(body)["artifacts"]
    assert len(dropped) == 2
    assert all(item["status"] == "LOST" for item in dropped)
    assert all(item["location"] == {"x": 0.413, "y": 0.627} for item in dropped)
    assert all(item["carrierId"] == "" for item in dropped)
    assert all(store.inventory("PELAGOS-01")[i]["location"] == {"x": 0.413, "y": 0.627}
               for i in range(2))
    store.close()
    sinking_registry.close()


def test_operator_crew_identity_is_stable_across_login_sessions(monkeypatch):
    from local_operator_server import LocalSessions

    monkeypatch.setenv("CORELESS_OPERATOR_CREW_ID", "pelagos-test-crew")
    sessions = LocalSessions()
    _, first = sessions.create()
    _, second = sessions.create()

    assert first.crew_id == "pelagos-test-crew"
    assert second.crew_id == "pelagos-test-crew"
    assert first.session_id != second.session_id


def test_operator_crew_identity_has_safe_single_operator_default(monkeypatch):
    from local_operator_server import LocalSessions

    monkeypatch.delenv("CORELESS_OPERATOR_CREW_ID", raising=False)
    _, context = LocalSessions().create()
    assert context.crew_id == "local-operator-crew"


def test_creator_studio_media_api_authenticates_and_serves_generated_assets(tmp_path):
    class FakeMedia:
        def status(self):
            return {"connected": True, "image_ready": True, "video_ready": False}

        def submit_image(self, **kwargs):
            self.kwargs = kwargs
            return {"job_id": "a" * 32, "status": "queued"}

        def submit_video(self, **kwargs):
            self.video_kwargs = kwargs
            return {"job_id": "c" * 32, "status": "queued", "media_type": "video"}

        def get_job(self, job_id):
            if job_id == "a" * 32:
                return {"job_id": job_id, "status": "completed", "asset_id": "b" * 32}
            if job_id == "c" * 32:
                return {"job_id": job_id, "status": "completed", "asset_id": "d" * 32, "media_type": "video"}
            return None

        def list_assets(self):
            return [{"asset_id": "b" * 32, "title": "Generated image"}]

        def read_asset(self, asset_id):
            return (b"image-bytes", "image/png", "generated.png") if asset_id == "b" * 32 else None

    page = tmp_path / "operator-display.html"
    page.write_text("operator", encoding="utf-8")
    creator = tmp_path / "creator-studio-mobile.html"
    creator.write_text("creator studio", encoding="utf-8")
    media = FakeMedia()
    app = create_lan_app(
        password="a-strong-test-password-123", page_path=page,
        creator_page_path=creator, creator_media_runtime=media,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
    )

    response, body = _request(app, "/creator-studio")
    assert response["status"] == "200 OK" and body == b"creator studio"
    response, body = _request(app, "/api/creator/status")
    assert response["status"] == "401 Unauthorized"

    response, _ = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]
    response, body = _request(app, "/api/creator/status", cookie=token)
    assert response["status"] == "200 OK" and json.loads(body)["image_ready"] is True

    payload = json.dumps({"prompt": "A cinematic village", "model": "photo.safetensors"}).encode()
    response, _ = _request(app, "/api/creator/images", method="POST", cookie=token,
                           origin="https://attacker.invalid", body=payload)
    assert response["status"] == "403 Forbidden"
    response, body = _request(app, "/api/creator/images", method="POST", cookie=token,
                              origin="https://127.0.0.1:8443", body=payload)
    assert response["status"] == "202 Accepted"
    assert json.loads(body)["job_id"] == "a" * 32

    response, body = _request(app, "/api/creator/jobs/" + "a" * 32, cookie=token)
    assert response["status"] == "200 OK" and json.loads(body)["status"] == "completed"

    response, _ = _request(app, "/api/creator/videos", method="POST", body=payload)
    assert response["status"] == "401 Unauthorized"
    response, _ = _request(app, "/api/creator/videos", method="POST", cookie=token,
                           origin="https://attacker.invalid", body=payload)
    assert response["status"] == "403 Forbidden"
    video_payload = json.dumps({"prompt": "A cinematic drone shot", "width": 640,
                                 "height": 360, "frames": 81, "fps": 16}).encode()
    response, body = _request(app, "/api/creator/videos", method="POST", cookie=token,
                              origin="https://127.0.0.1:8443", body=video_payload)
    assert response["status"] == "202 Accepted"
    assert json.loads(body)["media_type"] == "video"
    assert media.video_kwargs["frames"] == 81
    response, body = _request(app, "/api/creator/jobs/" + "c" * 32, cookie=token)
    assert response["status"] == "200 OK" and json.loads(body)["media_type"] == "video"

    response, body = _request(app, "/api/creator/assets", cookie=token)
    assert response["status"] == "200 OK" and json.loads(body)["assets"][0]["asset_id"] == "b" * 32
    response, body = _request(app, "/api/creator/assets/" + "b" * 32, cookie=token)
    assert response["status"] == "200 OK" and body == b"image-bytes"
    assert response["headers"]["Content-Type"] == "image/png"


def _minimal_glb():
    document = json.dumps({"asset": {"version": "2.0"}}).encode("utf-8")
    document += b" " * ((4 - len(document) % 4) % 4)
    total_length = 12 + 8 + len(document)
    return (
        b"glTF"
        + (2).to_bytes(4, "little")
        + total_length.to_bytes(4, "little")
        + len(document).to_bytes(4, "little")
        + b"JSON"
        + document
    )


def test_creator_character_model_upload_requires_auth_and_persists_glb(tmp_path):
    from ai.media_runtime import CreatorMediaRuntime

    page = tmp_path / "operator-display.html"
    page.write_text("creator studio", encoding="utf-8")
    runtime = CreatorMediaRuntime(library_dir=tmp_path / "creator-assets")
    app = create_lan_app(
        password="a-strong-test-password-123",
        page_path=page,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
        creator_media_runtime=runtime,
    )
    model = _minimal_glb()
    path = "/api/creator/characters/character-001/model"

    response, body = _request(
        app, path, method="POST", body=model, origin="https://127.0.0.1:8443",
        content_type="model/gltf-binary",
    )
    assert response["status"] == "401 Unauthorized"

    response, body = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    assert response["status"] == "200 OK"
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]

    response, body = _request(
        app, path, method="POST", body=model, cookie=token,
        origin="https://127.0.0.1:8443", content_type="model/gltf-binary",
    )
    assert response["status"] == "201 Created"
    saved = json.loads(body)
    assert saved["media_type"] == "character_model"
    assert saved["character_id"] == "character-001"
    assert saved["content_type"] == "model/gltf-binary"
    assert saved["bytes"] == len(model)
    raw, content_type, filename = runtime.read_asset(saved["asset_id"])
    assert raw == model
    assert content_type == "model/gltf-binary"
    assert filename.endswith(".glb")


def test_creator_character_model_rejects_invalid_glb_and_content_type(tmp_path):
    from ai.media_runtime import CreatorMediaRuntime

    runtime = CreatorMediaRuntime(library_dir=tmp_path / "creator-assets")
    try:
        runtime.save_character_model("character-001", b"glTF" + b"\\x00" * 20)
    except ValueError as exc:
        assert "GLB" in str(exc)
    else:
        raise AssertionError("malformed GLB must be rejected")
    assert runtime.list_assets() == []

    page = tmp_path / "operator-display.html"
    page.write_text("creator studio", encoding="utf-8")
    app = create_lan_app(
        password="a-strong-test-password-123",
        page_path=page,
        system=CorelessSystem(storage_path=tmp_path / "owned-machine.img"),
        creator_media_runtime=runtime,
    )
    response, body = _request(
        app, "/api/operator/login", method="POST",
        body=json.dumps({"password": "a-strong-test-password-123"}).encode(),
        origin="https://127.0.0.1:8443",
    )
    token = response["headers"]["Set-Cookie"].split(";", 1)[0]
    response, body = _request(
        app, "/api/creator/characters/character-001/model", method="POST",
        body=_minimal_glb(), cookie=token, origin="https://127.0.0.1:8443",
        content_type="application/octet-stream",
    )
    assert response["status"] == "415 Unsupported Media Type"
