"""Authenticated HTTPS LAN host for the read-only Coreless operator display.

Run from the repository root with a TLS certificate/key and a strong password
in CORELESS_OPERATOR_PASSWORD. Sessions are in-memory and expire on restart.
This is a small LAN deployment, not a substitute for a hardened public server.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import sys
import threading
import time
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs

from typing import Any
from wsgiref.simple_server import WSGIServer, WSGIRequestHandler, make_server
import ssl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "reference"))

from operator_telemetry import CorelessSessionAuthorizer, create_coreless_operator_app
from operator_display import OperatorViewState
from system import CorelessSystem
from vigil.security import AuthorizationContext
from vigil.spatial_snapshot import build_spatial_snapshot
from vigil.spatial_registry_store import SpatialRegistryStore
from vigil.workspace import SpatialWorkspace

SESSION_COOKIE = "coreless_operator_session"
SESSION_TTL_SECONDS = 30 * 60
MAX_LOGIN_ATTEMPTS = 8
LOGIN_WINDOW_SECONDS = 5 * 60


class LocalSessions:
    """In-memory opaque sessions with expiry, revocation, and simple throttling."""

    def __init__(self, *, ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._sessions: dict[str, tuple[float, AuthorizationContext]] = {}
        self._attempts: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        self._sessions = {k: v for k, v in self._sessions.items() if v[0] > now}
        self._attempts = {
            k: [t for t in times if now - t < LOGIN_WINDOW_SECONDS]
            for k, times in self._attempts.items()
            if any(now - t < LOGIN_WINDOW_SECONDS for t in times)
        }

    def can_attempt(self, peer: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            return len(self._attempts.get(peer, [])) < MAX_LOGIN_ATTEMPTS

    def record_attempt(self, peer: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            self._attempts.setdefault(peer, []).append(now)

    def create(self) -> tuple[str, AuthorizationContext]:
        token = secrets.token_urlsafe(32)
        context = AuthorizationContext(
            session_id=secrets.token_urlsafe(18),
            scopes=frozenset({"operator:read"}),
            # This single-operator LAN host needs a stable campaign identity across logins.
            # Deployments with multiple crews must inject authenticated per-user identities.
            crew_id=os.environ.get("CORELESS_OPERATOR_CREW_ID", "local-operator-crew").strip() or "local-operator-crew",
        )
        with self._lock:
            self._sessions[token] = (time.monotonic() + self._ttl, context)
        return token, context

    def resolve(self, token: str | None) -> AuthorizationContext | None:
        if not token:
            return None
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            item = self._sessions.get(token)
            return item[1] if item else None

    def revoke(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._sessions.pop(token, None)


def _json(start_response, status: str, payload: dict[str, Any], headers=None):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    response_headers = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "no-referrer"),
        ("Content-Security-Policy", "default-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"),
    ]
    response_headers.extend(headers or [])
    start_response(status, response_headers)
    return [body]


def _cookie_token(environ) -> str | None:
    cookie = SimpleCookie()
    try:
        cookie.load(environ.get("HTTP_COOKIE", ""))
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel else None
    except Exception:
        return None


def create_lan_app(
    *, password: str, system: CorelessSystem, page_path: Path | None = None,
    spatial_workspace: SpatialWorkspace | None = None,
    seafloor_campaign_store=None,
    historical_artifact_store=None,
    artifact_unit_resolver=None,
    artifact_unit_action_authorizer=None,
    artifact_custody_authorizer=None,
    artifact_discovery_authorizer=None,
    artifact_verified_survey_resolver=None,
    artifact_verified_survey_registry=None,
    artifact_sinking_validator=None,
    artifact_sinking_registry=None,
    creator_page_path: Path | None = None,
    creator_media_runtime=None,
):
    if not isinstance(password, str) or len(password) < 16:
        raise ValueError("CORELESS_OPERATOR_PASSWORD must contain at least 16 characters")
    page = page_path or ROOT / "operator-display.html"
    if not page.is_file():
        raise FileNotFoundError(page)

    creator_page = creator_page_path or ROOT / "creator-studio-mobile.html"
    if not creator_page.is_file():
        raise FileNotFoundError(creator_page)
    if creator_media_runtime is None:
        from ai.media_runtime import CreatorMediaRuntime
        creator_media_runtime = CreatorMediaRuntime.from_environment()

    if not isinstance(system, CorelessSystem):
        raise TypeError("system must be the active CorelessSystem instance")
    if spatial_workspace is not None and not isinstance(spatial_workspace, SpatialWorkspace):
        raise TypeError("spatial_workspace must be a SpatialWorkspace when provided")
    if seafloor_campaign_store is None:
        from vigil.seafloor_campaign_store import SeafloorCampaignStore
        database_path = os.environ.get(
            "CORELESS_SEAFLOOR_CAMPAIGN_DB",
            str(ROOT / "data" / "pelagos-campaign.sqlite3"),
        )
        seafloor_campaign_store = SeafloorCampaignStore(database_path)
    from vigil.seafloor_campaign_store import SeafloorCampaignStore
    if not isinstance(seafloor_campaign_store, SeafloorCampaignStore):
        raise TypeError("seafloor_campaign_store must be a SeafloorCampaignStore")
    if historical_artifact_store is None:
        from vigil.historical_artifact_catalog import build_artifact_catalog
        from vigil.historical_artifact_store import HistoricalArtifactStore
        artifact_db = os.environ.get(
            "CORELESS_HISTORICAL_ARTIFACT_DB",
            str(ROOT / "data" / "pelagos-historical-artifacts.sqlite3"),
        )
        historical_artifact_store = HistoricalArtifactStore(build_artifact_catalog(), artifact_db)
    from vigil.historical_artifact_store import HistoricalArtifactStore
    if not isinstance(historical_artifact_store, HistoricalArtifactStore):
        raise TypeError("historical_artifact_store must be a HistoricalArtifactStore")

    if artifact_verified_survey_registry is not None:
        from vigil.verified_survey_registry import VerifiedSurveyRegistry
        if not isinstance(artifact_verified_survey_registry, VerifiedSurveyRegistry):
            raise TypeError("artifact_verified_survey_registry must be a VerifiedSurveyRegistry")
        if artifact_verified_survey_resolver is not None:
            raise ValueError("supply either artifact_verified_survey_registry or artifact_verified_survey_resolver, not both")
        artifact_verified_survey_resolver = artifact_verified_survey_registry.resolve_verified_survey
    # Only a server-owned survey resolver can unlock discovery. Client-submitted
    # campaign reports remain indications and are deliberately not used here.
    if artifact_discovery_authorizer is None and callable(artifact_verified_survey_resolver):
        from vigil.historical_artifact_authority import make_artifact_discovery_authorizer
        artifact_discovery_authorizer = make_artifact_discovery_authorizer(
            resolve_unit=artifact_unit_resolver,
            resolve_verified_survey=artifact_verified_survey_resolver,
        )
    if artifact_sinking_registry is not None:
        from vigil.sinking_event_registry import SinkingEventRegistry
        if not isinstance(artifact_sinking_registry, SinkingEventRegistry):
            raise TypeError("artifact_sinking_registry must be a SinkingEventRegistry")
        if artifact_sinking_validator is not None:
            raise ValueError("supply either artifact_sinking_registry or artifact_sinking_validator, not both")
        artifact_sinking_validator = artifact_sinking_registry.resolve_sinking_event
    sessions = LocalSessions()
    telemetry = create_coreless_operator_app(
        system,
        authorize=CorelessSessionAuthorizer(),
        allowed_origins=(),
    )
    password_bytes = password.encode("utf-8")

    def app(environ, start_response):
        path = environ.get("PATH_INFO", "/")
        method = environ.get("REQUEST_METHOD", "GET").upper()
        peer = environ.get("REMOTE_ADDR", "unknown")
        token = _cookie_token(environ)
        context = sessions.resolve(token)
        # Never trust browser-supplied identity/scopes; populate only from server session storage.
        environ["coreless.authorization_context"] = context

        if path in ("/", "/operator-display.html") and method == "GET":
            body = page.read_bytes()
            start_response("200 OK", [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
                ("Referrer-Policy", "no-referrer"),
                ("Content-Security-Policy", "default-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"),
            ])
            return [body]

        if path in ("/creator-studio", "/creator-studio/", "/creator-studio-mobile.html") and method == "GET":
            body = creator_page.read_bytes()
            start_response("200 OK", [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
                ("Referrer-Policy", "no-referrer"),
                ("Content-Security-Policy", "default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"),
            ])
            return [body]

        if path == "/api/operator/login":
            if method != "POST":
                return _json(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, [("Allow", "POST")])
            origin = environ.get("HTTP_ORIGIN")
            expected_origin = "https://" + environ.get("HTTP_HOST", "")
            if not origin or origin != expected_origin:
                return _json(start_response, "403 Forbidden", {"error": "origin_not_allowed"})
            if not sessions.can_attempt(peer):
                return _json(start_response, "429 Too Many Requests", {"error": "try_later"}, [("Retry-After", "300")])
            try:
                length = int(environ.get("CONTENT_LENGTH") or "0")
                if length < 1 or length > 4096:
                    raise ValueError("invalid body size")
                payload = json.loads(environ["wsgi.input"].read(length).decode("utf-8"))
                supplied = payload.get("password") if isinstance(payload, dict) else None
                if not isinstance(supplied, str):
                    supplied = ""
            except Exception:
                supplied = ""
            sessions.record_attempt(peer)
            if not hmac.compare_digest(supplied.encode("utf-8"), password_bytes):
                return _json(start_response, "401 Unauthorized", {"error": "invalid_credentials"})
            sessions.revoke(token)
            new_token, _ = sessions.create()
            return _json(start_response, "200 OK", {"authenticated": True, "expires_in": SESSION_TTL_SECONDS}, [
                ("Set-Cookie", f"{SESSION_COOKIE}={new_token}; Path=/; Max-Age={SESSION_TTL_SECONDS}; HttpOnly; Secure; SameSite=Strict"),
            ])

        if path == "/api/operator/logout":
            if method != "POST":
                return _json(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, [("Allow", "POST")])
            origin = environ.get("HTTP_ORIGIN")
            expected_origin = "https://" + environ.get("HTTP_HOST", "")
            if not origin or origin != expected_origin:
                return _json(start_response, "403 Forbidden", {"error": "origin_not_allowed"})
            sessions.revoke(token)
            return _json(start_response, "200 OK", {"authenticated": False}, [
                ("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict"),
            ])

        if path == "/api/operator/session" and method == "GET":
            return _json(start_response, "200 OK", {
                "authenticated": context is not None,
                "expires_in": SESSION_TTL_SECONDS if context is not None else 0,
            })

        if path == "/api/creator/status":
            if method != "GET":
                return _json(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, [("Allow", "GET")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            try:
                return _json(start_response, "200 OK", creator_media_runtime.status())
            except Exception:
                return _json(start_response, "503 Service Unavailable", {"error": "creator_media_status_unavailable"})

        if path == "/api/creator/images":
            if method != "POST":
                return _json(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, [("Allow", "POST")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            origin = environ.get("HTTP_ORIGIN")
            expected_origin = "https://" + environ.get("HTTP_HOST", "")
            if not origin or origin != expected_origin:
                return _json(start_response, "403 Forbidden", {"error": "origin_not_allowed"})
            try:
                length = int(environ.get("CONTENT_LENGTH") or "0")
                if length < 1 or length > 12000:
                    raise ValueError("invalid body size")
                payload = json.loads(environ["wsgi.input"].read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("request body must be a JSON object")
                result = creator_media_runtime.submit_image(
                    prompt=payload.get("prompt"), model=payload.get("model", ""),
                    negative_prompt=payload.get("negative_prompt", "blurry, low detail, distorted anatomy, artifacts, text, watermark"),
                    width=payload.get("width", 1024), height=payload.get("height", 1024),
                    steps=payload.get("steps", 30), cfg=payload.get("cfg", 6.5),
                )
            except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                return _json(start_response, "400 Bad Request", {"error": "invalid_payload", "detail": str(exc)})
            except RuntimeError as exc:
                return _json(start_response, "503 Service Unavailable", {"error": "creator_media_unavailable", "detail": str(exc)})
            except Exception:
                return _json(start_response, "503 Service Unavailable", {"error": "creator_media_submission_failed"})
            return _json(start_response, "202 Accepted", result)

        if path == "/api/creator/videos":
            if method != "POST":
                return _json(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, [("Allow", "POST")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            origin = environ.get("HTTP_ORIGIN")
            expected_origin = "https://" + environ.get("HTTP_HOST", "")
            if not origin or origin != expected_origin:
                return _json(start_response, "403 Forbidden", {"error": "origin_not_allowed"})
            try:
                length = int(environ.get("CONTENT_LENGTH") or "0")
                if length < 1 or length > 12000:
                    raise ValueError("invalid body size")
                payload = json.loads(environ["wsgi.input"].read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("request body must be a JSON object")
                result = creator_media_runtime.submit_video(
                    prompt=payload.get("prompt"),
                    negative_prompt=payload.get("negative_prompt", "flicker, jitter, warped motion, distorted anatomy, artifacts, text, watermark"),
                    width=payload.get("width", 640), height=payload.get("height", 360),
                    frames=payload.get("frames", 81), fps=payload.get("fps", 16),
                    steps=payload.get("steps", 30), cfg=payload.get("cfg", 5.0),
                )
            except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                return _json(start_response, "400 Bad Request", {"error": "invalid_payload", "detail": str(exc)})
            except RuntimeError as exc:
                return _json(start_response, "503 Service Unavailable", {"error": "creator_video_unavailable", "detail": str(exc)})
            except Exception:
                return _json(start_response, "503 Service Unavailable", {"error": "creator_video_submission_failed"})
            return _json(start_response, "202 Accepted", result)

        if path.startswith("/api/creator/characters/") and path.endswith("/model"):
            if method != "POST":
                return _json(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, [("Allow", "POST")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            origin = environ.get("HTTP_ORIGIN")
            expected_origin = "https://" + environ.get("HTTP_HOST", "")
            if not origin or origin != expected_origin:
                return _json(start_response, "403 Forbidden", {"error": "origin_not_allowed"})
            character_id = path[len("/api/creator/characters/"):-len("/model")].strip("/")
            if not character_id or "/" in character_id or len(character_id) > 64:
                return _json(start_response, "400 Bad Request", {"error": "invalid_character_id"})
            if environ.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower() != "model/gltf-binary":
                return _json(start_response, "415 Unsupported Media Type", {"error": "glb_content_type_required"})
            try:
                length = int(environ.get("CONTENT_LENGTH") or "0")
                if length < 20 or length > 64 * 1024 * 1024:
                    raise ValueError("GLB upload must be between 12 bytes and 64 MB")
                raw = environ["wsgi.input"].read(length)
                if len(raw) != length:
                    raise ValueError("incomplete GLB upload")
                result = creator_media_runtime.save_character_model(character_id, raw)
            except (ValueError, TypeError) as exc:
                return _json(start_response, "400 Bad Request", {"error": "invalid_character_model", "detail": str(exc)})
            except Exception:
                return _json(start_response, "503 Service Unavailable", {"error": "character_model_save_failed"})
            return _json(start_response, "201 Created", result)

        if path.startswith("/api/creator/jobs/"):
            if method != "GET":
                return _json(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, [("Allow", "GET")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            job_id = path[len("/api/creator/jobs/"):]
            if not job_id or "/" in job_id:
                return _json(start_response, "404 Not Found", {"error": "not_found"})
            try:
                job = creator_media_runtime.get_job(job_id)
            except Exception:
                return _json(start_response, "503 Service Unavailable", {"error": "creator_job_status_unavailable"})
            if job is None:
                return _json(start_response, "404 Not Found", {"error": "not_found"})
            return _json(start_response, "200 OK", job)

        if path == "/api/creator/assets":
            if method != "GET":
                return _json(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, [("Allow", "GET")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            try:
                return _json(start_response, "200 OK", {"assets": creator_media_runtime.list_assets()})
            except Exception:
                return _json(start_response, "503 Service Unavailable", {"error": "creator_asset_library_unavailable"})

        if path.startswith("/api/creator/assets/"):
            if method != "GET":
                return _json(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, [("Allow", "GET")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            asset_id = path[len("/api/creator/assets/"):]
            if not asset_id or "/" in asset_id:
                return _json(start_response, "404 Not Found", {"error": "not_found"})
            try:
                asset = creator_media_runtime.read_asset(asset_id)
            except Exception:
                return _json(start_response, "503 Service Unavailable", {"error": "creator_asset_unavailable"})
            if asset is None:
                return _json(start_response, "404 Not Found", {"error": "not_found"})
            raw, content_type, filename = asset
            start_response("200 OK", [
                ("Content-Type", content_type), ("Content-Length", str(len(raw))),
                ("Content-Disposition", f'inline; filename="{filename}"'),
                ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                ("Referrer-Policy", "no-referrer"),
            ])
            return [raw]

        if path == "/api/vigil/alerts/acknowledge":
            if method != "POST":
                return _json(start_response, "405 Method Not Allowed",
                             {"error": "method_not_allowed"}, [("Allow", "POST")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            origin = environ.get("HTTP_ORIGIN")
            expected_origin = "https://" + environ.get("HTTP_HOST", "")
            if not origin or origin != expected_origin:
                return _json(start_response, "403 Forbidden", {"error": "origin_not_allowed"})
            if spatial_workspace is None or spatial_workspace.registry_store is None:
                return _json(start_response, "503 Service Unavailable", {
                    "error": "persistent_spatial_workspace_required",
                    "detail": "Persistent alert acknowledgements require a configured spatial registry.",
                })
            try:
                length = int(environ.get("CONTENT_LENGTH") or "0")
                if length < 1 or length > 4096:
                    raise ValueError("invalid body size")
                payload = json.loads(environ["wsgi.input"].read(length).decode("utf-8"))
                alert_id = payload.get("alert_id") if isinstance(payload, dict) else None
                acknowledged = payload.get("acknowledged", True) if isinstance(payload, dict) else True
                if not isinstance(alert_id, str) or not alert_id.strip() or not isinstance(acknowledged, bool):
                    raise ValueError("invalid acknowledgement payload")
                current = build_spatial_snapshot(spatial_workspace, now_ns=time.monotonic_ns())
                active_ids = {item["alert_id"] for item in current["sensor_health_alerts"]}
                if alert_id not in active_ids:
                    return _json(start_response, "409 Conflict", {
                        "error": "alert_not_active",
                        "detail": "The alert is no longer active; refresh the spatial snapshot.",
                    })
                spatial_workspace.set_sensor_alert_acknowledgement(
                    alert_id, acknowledged=acknowledged, acknowledged_by="authenticated_operator"
                )
            except ValueError as exc:
                return _json(start_response, "400 Bad Request", {"error": "invalid_payload", "detail": str(exc)})
            except Exception:
                return _json(start_response, "503 Service Unavailable", {
                    "error": "acknowledgement_unavailable",
                    "detail": "The alert acknowledgement could not be saved.",
                })
            return _json(start_response, "200 OK", {
                "alert_id": alert_id, "acknowledged": acknowledged,
            })

        if path == "/api/vigil/seafloor-survey":
            if method not in ("GET", "POST"):
                return _json(start_response, "405 Method Not Allowed",
                             {"error": "method_not_allowed"}, [("Allow", "GET, POST")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            if method == "POST":
                origin = environ.get("HTTP_ORIGIN")
                expected_origin = "https://" + environ.get("HTTP_HOST", "")
                if not origin or origin != expected_origin:
                    return _json(start_response, "403 Forbidden", {"error": "origin_not_allowed"})
            if method == "GET":
                query = parse_qs(environ.get("QUERY_STRING", ""), strict_parsing=False)
                world_seed = query.get("world_seed", [""])[0]
                if not world_seed:
                    return _json(start_response, "400 Bad Request",
                                 {"error": "invalid_query", "detail": "world_seed is required"})
                try:
                    payload = seafloor_campaign_store.export_survey(world_seed)
                except ValueError as exc:
                    return _json(start_response, "400 Bad Request",
                                 {"error": "invalid_query", "detail": str(exc)})
                return _json(start_response, "200 OK", payload)
            try:
                length = int(environ.get("CONTENT_LENGTH") or "0")
                if length < 1 or length > 2_000_000:
                    raise ValueError("invalid body size")
                payload = json.loads(environ["wsgi.input"].read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("request body must be a JSON object")
                result = seafloor_campaign_store.merge_report(
                    payload, crew_id=context.crew_id or context.session_id
                )
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                return _json(start_response, "400 Bad Request",
                             {"error": "invalid_payload", "detail": str(exc)})
            except Exception:
                return _json(start_response, "503 Service Unavailable", {
                    "error": "seafloor_survey_unavailable",
                    "detail": "The campaign survey could not be saved.",
                })
            return _json(start_response, "200 OK", result)

        if path == "/api/vigil/historical-artifacts":
            if method not in ("GET", "POST"):
                return _json(start_response, "405 Method Not Allowed",
                             {"error": "method_not_allowed"}, [("Allow", "GET, POST")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            if method == "POST":
                origin = environ.get("HTTP_ORIGIN")
                expected_origin = "https://" + environ.get("HTTP_HOST", "")
                if not origin or origin != expected_origin:
                    return _json(start_response, "403 Forbidden", {"error": "origin_not_allowed"})
            if method == "GET":
                query = parse_qs(environ.get("QUERY_STRING", ""), strict_parsing=False)
                seeds = query.get("world_seed", [])
                if len(seeds) != 1 or not seeds[0]:
                    return _json(start_response, "400 Bad Request",
                                 {"error": "invalid_query", "detail": "exactly one world_seed is required"})
                try:
                    inventory = historical_artifact_store.inventory(seeds[0])
                except ValueError as exc:
                    return _json(start_response, "400 Bad Request",
                                 {"error": "invalid_query", "detail": str(exc)})
                return _json(start_response, "200 OK", {
                    "schema": "vigil.historical-artifact-ledger", "version": 1,
                    "world_seed": seeds[0], "count": len(inventory), "artifacts": inventory,
                })
            try:
                length = int(environ.get("CONTENT_LENGTH") or "0")
                if length < 1 or length > 16384:
                    raise ValueError("invalid body size")
                payload = json.loads(environ["wsgi.input"].read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("request body must be a JSON object")
                seed, action, artifact_id = payload.get("world_seed"), payload.get("action"), payload.get("artifact_id")
                if not isinstance(seed, str) or not seed.strip() or not isinstance(action, str) or not action.strip():
                    raise ValueError("world_seed and action are required strings")
                if action != "drop_all_on_sinking" and (not isinstance(artifact_id, str) or not artifact_id.strip()):
                    raise ValueError("artifact_id is required for this action")
                # Crew identity comes only from the authenticated server session.
                crew_id = context.crew_id or context.session_id
                if action == "discover":
                    if not callable(artifact_discovery_authorizer) or artifact_discovery_authorizer(crew_id, seed, artifact_id) is not True:
                        return _json(start_response, "403 Forbidden", {"error": "discovery_not_authorized"})
                    result = historical_artifact_store.discover(seed, artifact_id)
                elif action in ("collect", "lose"):
                    unit_id = payload.get("unit_id")
                    if not isinstance(unit_id, str) or not unit_id.strip():
                        raise ValueError("unit_id is required")
                    if not callable(artifact_unit_action_authorizer) or artifact_unit_action_authorizer(crew_id, unit_id, action) is not True:
                        return _json(start_response, "403 Forbidden", {"error": "unit_not_authorized"})
                    unit = artifact_unit_resolver(unit_id) if callable(artifact_unit_resolver) else None
                    if unit is None:
                        return _json(start_response, "503 Service Unavailable", {"error": "authoritative_unit_state_unavailable"})
                    result = (historical_artifact_store.collect(seed, artifact_id, unit_id, unit)
                              if action == "collect" else historical_artifact_store.lose(seed, artifact_id, unit_id, unit))
                elif action in ("transfer", "capture"):
                    source_id, target_id = payload.get("from_unit_id"), payload.get("to_unit_id")
                    if not isinstance(source_id, str) or not isinstance(target_id, str):
                        raise ValueError("from_unit_id and to_unit_id are required")
                    if not callable(artifact_custody_authorizer) or artifact_custody_authorizer(crew_id, source_id, target_id, action) is not True:
                        return _json(start_response, "403 Forbidden", {"error": "custody_action_not_authorized"})
                    if not callable(artifact_unit_resolver):
                        return _json(start_response, "503 Service Unavailable", {"error": "authoritative_unit_state_unavailable"})
                    source, target = artifact_unit_resolver(source_id), artifact_unit_resolver(target_id)
                    if source is None or target is None:
                        return _json(start_response, "503 Service Unavailable", {"error": "authoritative_unit_state_unavailable"})
                    result = historical_artifact_store.transfer(seed, artifact_id, source_id, target_id, source, target, capture=(action == "capture"))
                elif action in ("drop_on_sinking", "drop_all_on_sinking"):
                    unit_id, event_id = payload.get("unit_id"), payload.get("sinking_event_id")
                    if not isinstance(unit_id, str) or not isinstance(event_id, str):
                        raise ValueError("unit_id and sinking_event_id are required")
                    if not callable(artifact_sinking_validator):
                        return _json(start_response, "503 Service Unavailable", {"error": "sinking_event_validation_unavailable"})
                    event = artifact_sinking_validator(crew_id, seed, unit_id, event_id)
                    if not isinstance(event, dict):
                        return _json(start_response, "403 Forbidden", {"error": "sinking_event_not_authorized"})
                    # Use the authoritative position at the actual sinking event;
                    # client coordinates and stale tracks are ignored.
                    if action == "drop_all_on_sinking":
                        result = historical_artifact_store.drop_all_on_sinking(
                            seed, unit_id, sinking_x=event.get("x"), sinking_y=event.get("y"),
                            sink_event_authorized=True,
                        )
                    else:
                        result = historical_artifact_store.drop_on_sinking(seed, artifact_id, unit_id,
                            last_known_x=event.get("x"), last_known_y=event.get("y"), sink_event_authorized=True)
                else:
                    return _json(start_response, "400 Bad Request", {"error": "unsupported_action"})
            except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                return _json(start_response, "409 Conflict", {"error": "action_rejected", "detail": str(exc)})
            except Exception:
                return _json(start_response, "503 Service Unavailable", {"error": "historical_artifact_action_unavailable"})
            return _json(start_response, "200 OK", (
                {"ok": True, "artifacts": result}
                if action == "drop_all_on_sinking"
                else {"ok": True, "artifact": result}
            ))

        if path == "/api/vigil/spatial":
            if method != "GET":
                return _json(start_response, "405 Method Not Allowed",
                             {"error": "method_not_allowed"}, [("Allow", "GET")])
            if context is None:
                return _json(start_response, "401 Unauthorized", {"error": "unauthorized"})
            if spatial_workspace is None:
                return _json(start_response, "503 Service Unavailable", {
                    "error": "spatial_not_configured",
                    "detail": "No VIGIL spatial workspace was attached to this operator session.",
                })
            try:
                # Spatial observations use monotonic nanoseconds; wall-clock epoch time would
                # make otherwise fresh sensor readings appear ancient or future-dated.
                payload = build_spatial_snapshot(spatial_workspace, now_ns=time.monotonic_ns())
            except Exception:
                # Keep exception internals and local paths out of the authenticated API.
                return _json(start_response, "503 Service Unavailable", {
                    "error": "spatial_snapshot_unavailable",
                    "detail": "The current spatial snapshot could not be assembled.",
                })
            return _json(start_response, "200 OK", payload)

        if path == "/api/operator/state":
            return telemetry(environ, start_response)

        if method != "GET":
            return _json(start_response, "405 Method Not Allowed", {"error": "method_not_allowed"}, [("Allow", "GET")])
        return _json(start_response, "404 Not Found", {"error": "not_found"})

    return app


def serve_lan(
    system: CorelessSystem,
    *,
    host: str,
    port: int,
    cert_path: str | Path,
    key_path: str | Path,
    password: str,
    spatial_workspace: SpatialWorkspace | None = None,
    historical_artifact_store=None,
    artifact_unit_resolver=None,
    artifact_unit_action_authorizer=None,
    artifact_custody_authorizer=None,
    artifact_verified_survey_resolver=None,
    artifact_verified_survey_registry=None,
    artifact_sinking_validator=None,
    artifact_sinking_registry=None,
    creator_page_path: Path | None = None,
    creator_media_runtime=None,
) -> None:
    """Serve the operator display against the caller's already-running machine.

    Artifact discovery/custody remains fail-closed unless the caller supplies
    resolvers backed by the authoritative running simulation.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(cert_path), str(key_path))
    server = make_server(
        host,
        port,
        create_lan_app(
            password=password, system=system, spatial_workspace=spatial_workspace,
            historical_artifact_store=historical_artifact_store,
            artifact_unit_resolver=artifact_unit_resolver,
            artifact_unit_action_authorizer=artifact_unit_action_authorizer,
            artifact_custody_authorizer=artifact_custody_authorizer,
            artifact_verified_survey_resolver=artifact_verified_survey_resolver,
            artifact_verified_survey_registry=artifact_verified_survey_registry,
            artifact_sinking_validator=artifact_sinking_validator,
            artifact_sinking_registry=artifact_sinking_registry,
            creator_page_path=creator_page_path,
            creator_media_runtime=creator_media_runtime,
        ),
        server_class=WSGIServer,
        handler_class=QuietHandler,
    )
    server.socket = context.wrap_socket(server.socket, server_side=True)
    print(f"Coreless operator display listening at https://{host}:{port}/")
    print("The browser is a remote terminal; this process retains machine ownership.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


class QuietHandler(WSGIRequestHandler):
    def log_message(self, fmt, *args):
        # Avoid logging cookies, request bodies, or other potentially sensitive data.
        print("LAN operator server:", fmt % args)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the Coreless operator display with its persistent machine.")
    parser.add_argument("--host", default="127.0.0.1", help="bind address; use 0.0.0.0 to allow LAN clients")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--image", type=Path, required=True, help="persistent Coreless machine image path; must not be open by another process")
    parser.add_argument("--spatial-db", type=Path, help="persistent VIGIL spatial registry path; defaults beside the machine image")
    parser.add_argument("--blueprint", type=Path, help="optional versioned VIGIL blueprint JSON manifest to import and activate")
    parser.add_argument("--level", help="optional floor/level ID to select for the spatial overlay")
    parser.add_argument("--cert", default=os.environ.get("CORELESS_TLS_CERT"), help="TLS certificate PEM path")
    parser.add_argument("--key", default=os.environ.get("CORELESS_TLS_KEY"), help="TLS private key PEM path")
    args = parser.parse_args()
    password = os.environ.get("CORELESS_OPERATOR_PASSWORD", "")
    if len(password) < 16:
        parser.error("set CORELESS_OPERATOR_PASSWORD to a unique password of at least 16 characters")
    if not args.cert or not args.key:
        parser.error("TLS is required: provide --cert/--key or CORELESS_TLS_CERT/CORELESS_TLS_KEY")
    system = CorelessSystem(storage_path=args.image)
    system.boot()
    spatial_database = args.spatial_db or args.image.with_name(args.image.name + ".vigil-spatial.sqlite3")
    spatial_store = SpatialRegistryStore(str(spatial_database))
    from vigil.historical_artifact_catalog import build_artifact_catalog
    from vigil.historical_artifact_store import HistoricalArtifactStore
    artifact_database = Path(os.environ.get("CORELESS_HISTORICAL_ARTIFACT_DB", str(args.image.with_name(args.image.name + ".historical-artifacts.sqlite3"))))
    artifact_store = HistoricalArtifactStore(build_artifact_catalog(), artifact_database)
    from vigil.sinking_event_registry import SinkingEventRegistry
    sinking_database = Path(os.environ.get(
        "CORELESS_SINKING_EVENT_DB",
        str(args.image.with_name(args.image.name + ".sinking-events.sqlite3")),
    ))
    sinking_registry = SinkingEventRegistry(sinking_database)
    spatial_workspace = SpatialWorkspace(registry_store=spatial_store)
    if args.blueprint:
        spatial_workspace.import_blueprint(args.blueprint.read_bytes(), activate=True)
    active_model = spatial_workspace.active_model
    if args.level:
        spatial_workspace.select_level(args.level)
    elif active_model is not None:
        # Do not silently stack separate floor plans in the same 2-D viewport.
        levels = sorted({feature.level for feature in active_model.features if feature.level})
        if levels:
            spatial_workspace.select_level(levels[0])
    try:
        serve_lan(
            system, host=args.host, port=args.port, cert_path=args.cert, key_path=args.key,
            password=password, spatial_workspace=spatial_workspace,
            historical_artifact_store=artifact_store,
            artifact_sinking_registry=sinking_registry,
        )
    finally:
        system.machine.save_state()
        spatial_store.close()
        artifact_store.close()
        sinking_registry.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
