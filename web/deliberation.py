"""Web entry for deliberation: read-only HTTP API, WS progress and safety bounds."""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import threading
import time
from pathlib import Path
from collections import deque
from typing import Any, Mapping

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from agent.deliberation.canonical import strict_json_loads
from agent.deliberation.runtime.errors import DeliberationError
from agent.deliberation.runtime.request import (
    load_request_file,
    parse_request_config,
    resolve_input_path,
)
from agent.deliberation.runtime.scope import validate_web_exposure
from agent.deliberation.runtime.service import DeliberationService
from agent.deliberation.runtime.views import read_safe_events, sanitize_external

_DISABLED = "deliberation_web_disabled"


def _is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in (
        "127.0.0.1", "localhost", "::1", "0:0:0:0:0:0:0:1"
    )


def _scope_bind_host(scope: Mapping[str, Any] | None) -> str | None:
    """Read the actual bound socket host from the ASGI scope when available.

    Starlette TestClient uses the synthetic host "testserver"; ignore it so
    config-driven tests behave as loopback unless configured otherwise.
    """
    if not isinstance(scope, Mapping):
        return None
    server = scope.get("server")
    if isinstance(server, (tuple, list)) and server:
        host = server[0]
        if isinstance(host, str) and host and host != "testserver":
            return host
    return None


def _host_values_external(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    for raw in value.split(","):
        host = raw.strip()
        if not host:
            continue
        if host.startswith("["):
            host = host[1:].split("]", 1)[0]
        elif host.count(":") == 1:
            host = host.rsplit(":", 1)[0]
        if host.lower() == "testserver":
            continue
        if not _is_loopback(host):
            return True
    return False


def _headers_indicate_external(headers: Mapping[str, Any]) -> bool:
    """Detect loopback-bound apps serving external traffic through a reverse proxy."""
    for name in ("host", "x-forwarded-host"):
        try:
            value = headers.get(name)
        except Exception:  # noqa: BLE001
            value = None
        if _host_values_external(value):
            return True
    try:
        forwarded_for = headers.get("x-forwarded-for")
    except Exception:  # noqa: BLE001
        forwarded_for = None
    if isinstance(forwarded_for, str):
        for part in forwarded_for.split(","):
            candidate = part.strip()
            if not candidate:
                continue
            if candidate.startswith("["):
                candidate = candidate[1:].split("]", 1)[0]
            elif candidate.count(":") == 1:
                candidate = candidate.split(":", 1)[0]
            if candidate and not _is_loopback(candidate):
                return True
    return False


def _error_status(code: str) -> int:
    if code in (
        "web_disabled",
        "deliberation_web_disabled",
        "workspace_not_allowed",
        "web_auth_required",
        "web_auth_invalid",
        "auth_required",
    ):
        return 401 if code in ("web_auth_required", "web_auth_invalid", "auth_required") else 403
    if code in ("rate_limited", "per_workspace_concurrency_exceeded", "max_concurrent_deliberations_exceeded"):
        return 429
    if code in ("not_found", "evidence_not_found"):
        return 404
    if code in ("already_terminal", "not_owner", "not_terminal", "orphaned", "incomplete"):
        return 409
    if code in ("persistence_error", "accounting_incomplete", "internal_error", "finalize_failed"):
        return 500
    if code in (
        "invalid_config",
        "unknown_config_field",
        "forbidden_config_field",
        "invalid_profile",
        "unknown_profile",
        "missing_profile",
        "missing_input",
        "invalid_input",
        "input_not_found",
        "invalid_input_path",
        "invalid_limits",
        "limit_exceeds_deployment",
        "limit_oversubscription_rejected",
        "missing_cost_limit",
        "invalid_participants",
        "invalid_participant",
        "invalid_analyst",
        "model_not_allowed",
        "model_not_configured",
        "unknown_provider",
        "debate_not_supported_phase1",
        "invalid_view",
        "invalid_view_option",
        "graph_limit_rejected",
    ):
        return 400
    return 400


def _error_response(exc: DeliberationError, *, extra: Mapping[str, Any] | None = None) -> JSONResponse:
    body = {"ok": False, **exc.to_dict(), "status": exc.code}
    if extra:
        body.update(extra)
    return JSONResponse(body, status_code=_error_status(exc.code))


class WebDeliberationManager:
    """Per-workspace deliberation services, auth, rate limiting and concurrency."""

    def __init__(self, session_manager: Any, config: Any) -> None:
        self.session_manager = session_manager
        self.config = config
        self.settings = config.deliberation.web
        self._services: dict[str, DeliberationService] = {}
        self._rate: dict[str, deque[float]] = {}
        self._host = self.settings.host
        self._start_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.settings.enabled)

    def require_enabled(self) -> None:
        if not self.enabled:
            raise DeliberationError(
                _DISABLED,
                "deliberation Web entry is disabled (deliberation.web.enabled=false)",
                exit_code=403,
            )

    def check_auth(
        self, headers: Mapping[str, Any], *, bind_host: str | None = None
    ) -> None:
        configured_loopback = _is_loopback(self._host)
        scope_loopback = True if bind_host is None else _is_loopback(bind_host)
        if configured_loopback and scope_loopback and not _headers_indicate_external(headers):
            return
        # Non-loopback exposure (config bind OR actual accepted socket local
        # address, e.g. behind a loopback reverse proxy) always requires auth.
        token = os.environ.get(self.settings.auth_token_env, "")
        if not token:
            raise DeliberationError(
                "web_auth_required",
                "non-loopback deliberation Web exposure requires an auth token",
                exit_code=401,
            )
        supplied = ""
        auth_header = headers.get("authorization") if hasattr(headers, "get") else None
        if isinstance(auth_header, str) and auth_header.lower().startswith("bearer "):
            supplied = auth_header[7:].strip()
        alt = headers.get("x-asterwynd-deliberation-token") if hasattr(headers, "get") else None
        if isinstance(alt, str) and alt:
            supplied = alt.strip()
        if not supplied or not hmac.compare_digest(supplied, token):
            raise DeliberationError(
                "web_auth_invalid",
                "invalid or missing deliberation Web auth token",
                exit_code=401,
            )

    def resolve_workspace(self, workspace: str | None) -> Any:
        try:
            return self.session_manager.resolve_workspace(workspace)
        except ValueError as exc:
            raise DeliberationError(
                "workspace_not_allowed",
                "workspace is not in the configured allowlist",
                detail={"workspace": workspace},
                exit_code=403,
            ) from exc

    def _manager_for_workspace(self, workspace: Any):
        try:
            for session in list(self.session_manager._sessions.values()):
                if getattr(session, "workspace_root", None) == workspace:
                    manager = getattr(getattr(session, "agent", None), "subagent_manager", None)
                    if manager is not None:
                        return manager
        except Exception:  # noqa: BLE001
            pass
        return None

    def service_for(self, workspace: Any) -> DeliberationService:
        key = str(workspace)
        service = self._services.get(key)
        if service is not None:
            return service
        service = DeliberationService.from_config(
            self.config,
            workspace=workspace,
            manager=self._manager_for_workspace(workspace),
        )
        if service.scope is not None:
            validate_web_exposure(service.scope)
        self._services[key] = service
        return service

    def assert_workspace(self, service: DeliberationService, deliberation_id: str, ws: Any) -> None:
        """Cross-workspace isolation even when deployment state_root is shared."""
        try:
            plan = service.store.read_artifact_json(deliberation_id, "delib.plan") or {}
            if not isinstance(plan, Mapping):
                plan = {}
            owner = plan.get("workspace_root")
            if not owner:
                inp = service.store.read_artifact_json(deliberation_id, "delib.input") or {}
                if isinstance(inp, Mapping):
                    owner = inp.get("workspace_root")
        except Exception:  # noqa: BLE001
            owner = None
        if not owner:
            # Fail closed: legacy/unowned artifacts are not visible cross-workspace.
            raise DeliberationError(
                "not_found",
                f"deliberation {deliberation_id!r} was not found in this workspace",
                exit_code=404,
            )
        try:
            mismatch = Path(owner).resolve() != Path(ws).resolve()
        except Exception:  # noqa: BLE001
            mismatch = True
        if mismatch:
            raise DeliberationError(
                "not_found",
                f"deliberation {deliberation_id!r} was not found in this workspace",
                exit_code=404,
            )

    def check_rate(self, workspace_key: str) -> None:
        limit = int(self.settings.rate_limit_per_min)
        if limit <= 0:
            return
        now = time.monotonic()
        bucket = self._rate.setdefault(workspace_key, deque())
        while bucket and now - bucket[0] > 60.0:
            bucket.popleft()
        if len(bucket) >= limit:
            raise DeliberationError(
                "rate_limited",
                f"deliberation start rate limit exceeded ({limit}/min) for workspace",
                detail={"limit_per_min": limit},
                exit_code=429,
            )
        bucket.append(now)

    def check_concurrency(self, workspace_key: str, service: DeliberationService) -> None:
        limit = int(self.settings.per_workspace_concurrency)
        if limit <= 0:
            return
        active = service.active_count()
        if active >= limit:
            raise DeliberationError(
                "per_workspace_concurrency_exceeded",
                f"workspace already has {active} active deliberation(s) (limit {limit})",
                detail={"active": active, "limit": limit},
                exit_code=429,
            )

    def check_deployment_concurrency(self) -> None:
        limits = getattr(getattr(self.config, "deliberation", None), "limits", None)
        limit = int(getattr(limits, "max_concurrent_deliberations", 0) or 0)
        if limit <= 0:
            return
        active = sum(service.active_count() for service in self._services.values())
        if active >= limit:
            raise DeliberationError(
                "max_concurrent_deliberations_exceeded",
                f"active deliberations {active} reached deployment limit {limit}",
                detail={"active": active, "limit": limit},
                exit_code=429,
            )

    def start_for_workspace(
        self, service: DeliberationService, workspace: Any, request: Any
    ) -> Any:
        """Atomically check per-workspace and deployment-wide concurrency, then start."""
        with self._start_lock:
            self.check_deployment_concurrency()
            self.check_concurrency(str(workspace), service)
            return service.start(request, manager=getattr(service, "manager", None))


def _extract_request(body: Any, service: DeliberationService):
    if not isinstance(body, Mapping):
        raise DeliberationError("invalid_config", "request body must be a JSON object", exit_code=400)
    data = dict(body)
    dry_run = data.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise DeliberationError("invalid_config", "dry_run must be a boolean", exit_code=400)
    if "config" in data and set(data) <= {"config", "dry_run"}:
        raw = data["config"]
        if isinstance(raw, str):
            text = raw.strip()
            if text.startswith("{"):
                try:
                    return parse_request_config(strict_json_loads(text)), dry_run
                except Exception as exc:  # noqa: BLE001
                    raise DeliberationError("invalid_config", f"config parse error: {exc}", exit_code=400) from exc
            scope = service.scope
            if scope is None:
                raise DeliberationError("missing_scope", "deliberation scope is not configured")
            path = resolve_input_path(text, scope)
            return load_request_file(path), dry_run
        if isinstance(raw, Mapping):
            return parse_request_config(raw), dry_run
        raise DeliberationError(
            "invalid_config", "config must be an object or relative path string", exit_code=400
        )
    request_raw = {key: value for key, value in data.items() if key != "dry_run"}
    return parse_request_config(request_raw), dry_run


def register_deliberation_routes(
    app: FastAPI,
    *,
    session_manager: Any,
    config: Any,
) -> WebDeliberationManager:
    manager = WebDeliberationManager(session_manager, config)
    app.state.deliberation_manager = manager

    async def _guard_http(request: Request) -> None:
        manager.require_enabled()
        manager.check_auth(
            request.headers, bind_host=_scope_bind_host(getattr(request, "scope", None))
        )

    @app.get("/api/deliberations")
    async def api_deliberations(request: Request, workspace: str | None = None, status: str | None = None):
        try:
            await _guard_http(request)
            ws = manager.resolve_workspace(workspace)
            service = manager.service_for(ws)
            items = service.list(workspace=ws, status=status)
            return JSONResponse(
                {"workspace": str(ws), "deliberations": items},
            )
        except DeliberationError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001
            return _error_response(
                DeliberationError("internal_error", f"{type(exc).__name__}: {exc}", exit_code=500)
            )

    @app.post("/api/deliberations")
    async def api_deliverations_start(request: Request, workspace: str | None = None):
        try:
            await _guard_http(request)
            ws = manager.resolve_workspace(workspace)
            service = manager.service_for(ws)
            try:
                body = await request.json()
            except Exception as exc:  # noqa: BLE001
                raise DeliberationError("invalid_config", f"invalid JSON body: {exc}", exit_code=400) from exc
            req_cfg, dry_run = _extract_request(body, service)
            manager.check_rate(str(ws))
            if dry_run:
                info = service.dry_run(req_cfg)
                return JSONResponse({"dry_run": True, "workspace": str(ws), **info})
            handle = manager.start_for_workspace(service, ws, req_cfg)
            return JSONResponse({"workspace": str(ws), **handle.to_dict()})
        except DeliberationError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001
            return _error_response(
                DeliberationError("internal_error", f"{type(exc).__name__}: {exc}", exit_code=500)
            )

    @app.get("/api/deliberations/{deliberation_id}")
    async def api_deliberation_detail(
        request: Request, deliberation_id: str, workspace: str | None = None
    ):
        try:
            await _guard_http(request)
            ws = manager.resolve_workspace(workspace)
            service = manager.service_for(ws)
            manager.assert_workspace(service, deliberation_id, ws)
            detail = service.detail(deliberation_id)
            return JSONResponse({"workspace": str(ws), **detail})
        except DeliberationError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001
            return _error_response(
                DeliberationError("internal_error", f"{type(exc).__name__}: {exc}", exit_code=500)
            )

    @app.get("/api/deliberations/{deliberation_id}/report")
    async def api_deliberation_report(
        request: Request,
        deliberation_id: str,
        view: str = "report",
        offset: int = 0,
        limit: int = 4000,
        section: str | None = None,
        conclusion_id: str | None = None,
        evidence_id: str | None = None,
        workspace: str | None = None,
    ):
        try:
            await _guard_http(request)
            ws = manager.resolve_workspace(workspace)
            service = manager.service_for(ws)
            manager.assert_workspace(service, deliberation_id, ws)
            data = service.report_view(
                deliberation_id,
                view=view,
                offset=offset,
                limit=limit,
                section=section,
                conclusion_id=conclusion_id,
                evidence_id=evidence_id,
            )
            return JSONResponse({"workspace": str(ws), **data})
        except DeliberationError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001
            return _error_response(
                DeliberationError("internal_error", f"{type(exc).__name__}: {exc}", exit_code=500)
            )

    @app.get("/api/deliberations/{deliberation_id}/evidence/{evidence_id}")
    async def api_deliberation_evidence(
        request: Request,
        deliberation_id: str,
        evidence_id: str,
        workspace: str | None = None,
    ):
        try:
            await _guard_http(request)
            ws = manager.resolve_workspace(workspace)
            service = manager.service_for(ws)
            manager.assert_workspace(service, deliberation_id, ws)
            data = service.evidence(deliberation_id, evidence_id)
            return JSONResponse({"workspace": str(ws), **data})
        except DeliberationError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001
            return _error_response(
                DeliberationError("internal_error", f"{type(exc).__name__}: {exc}", exit_code=500)
            )

    @app.post("/api/deliberations/{deliberation_id}/groups/{group_id}/revoke")
    async def api_deliberation_group_revoke(
        request: Request,
        deliberation_id: str,
        group_id: str,
        workspace: str | None = None,
    ):
        try:
            await _guard_http(request)
            ws = manager.resolve_workspace(workspace)
            service = manager.service_for(ws)
            manager.assert_workspace(service, deliberation_id, ws)
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001
                body = {}
            reason = body.get("reason") if isinstance(body, Mapping) else None
            result = service.revoke_group(
                deliberation_id, group_id, reason=str(reason or "user revoked")
            )
            return JSONResponse({"ok": True, "workspace": str(ws), **result})
        except DeliberationError as exc:
            return _error_response(exc, extra={"status": exc.code})
        except Exception as exc:  # noqa: BLE001
            return _error_response(
                DeliberationError("internal_error", f"{type(exc).__name__}: {exc}", exit_code=500)
            )

    @app.post("/api/deliberations/{deliberation_id}/cancel")
    async def api_deliberation_cancel(
        request: Request, deliberation_id: str, workspace: str | None = None
    ):
        try:
            await _guard_http(request)
            ws = manager.resolve_workspace(workspace)
            service = manager.service_for(ws)
            manager.assert_workspace(service, deliberation_id, ws)
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001
                body = {}
            reason = body.get("reason") if isinstance(body, Mapping) else None
            handle = service.cancel(
                deliberation_id,
                reason=str(reason or "user requested"),
            )
            return JSONResponse(
                {
                    "ok": True,
                    "cancel_requested": True,
                    "workspace": str(ws),
                    **handle.to_dict(),
                }
            )
        except DeliberationError as exc:
            return _error_response(exc, extra={"status": exc.code})
        except Exception as exc:  # noqa: BLE001
            return _error_response(
                DeliberationError("internal_error", f"{type(exc).__name__}: {exc}", exit_code=500)
            )

    @app.get("/api/deliberations/{deliberation_id}/workflow")
    async def api_deliberation_workflow(
        request: Request, deliberation_id: str, workspace: str | None = None
    ):
        try:
            await _guard_http(request)
            ws = manager.resolve_workspace(workspace)
            service = manager.service_for(ws)
            manager.assert_workspace(service, deliberation_id, ws)
            graph = service.safe_workflow_graph(deliberation_id)
            return JSONResponse({"workspace": str(ws), **graph})
        except DeliberationError as exc:
            return _error_response(exc)
        except Exception as exc:  # noqa: BLE001
            return _error_response(
                DeliberationError("internal_error", f"{type(exc).__name__}: {exc}", exit_code=500)
            )

    @app.websocket("/ws/deliberations/{deliberation_id}")
    async def ws_deliberation(ws: WebSocket, deliberation_id: str):
        await ws.accept()
        try:
            manager.require_enabled()
            manager.check_auth(
                ws.headers, bind_host=_scope_bind_host(getattr(ws, "scope", None))
            )
            ws_path = manager.resolve_workspace(ws.query_params.get("workspace") or None)
            service = manager.service_for(ws_path)
            manager.assert_workspace(service, deliberation_id, ws_path)
            detail = service.detail(deliberation_id)
            graph = service.safe_workflow_graph(deliberation_id)
            events = read_safe_events(
                service.store,
                deliberation_id,
                limit=200,
                include_workflow_node_events=True,
            )
            last_seq = max(
                [e.get("seq") for e in events if isinstance(e.get("seq"), int)], default=0
            )
            await ws.send_json(
                {
                    "type": "deliberation_snapshot",
                    "workspace": str(ws_path),
                    "deliberation": detail,
                    "workflow": graph,
                    "events": events,
                }
            )
            last_status = detail.get("status")
            last_graph_key = json.dumps(graph, ensure_ascii=False, sort_keys=True)

            def _ws_terminal(item: Mapping[str, Any]) -> bool:
                return bool(
                    item.get("terminal")
                    or item.get("published")
                    or item.get("status") in ("orphaned", "incomplete", "terminal", "published")
                )

            if _ws_terminal(detail):
                return
            while True:
                try:
                    msg = await asyncio.wait_for(ws.receive_text(), timeout=0.2)
                    if isinstance(msg, str) and msg.strip() == "ping":
                        await ws.send_json({"type": "pong"})
                except asyncio.TimeoutError:
                    pass
                except WebSocketDisconnect:
                    return
                new_events = read_safe_events(
                    service.store,
                    deliberation_id,
                    limit=200,
                    include_workflow_node_events=True,
                )
                for event in new_events:
                    seq = event.get("seq")
                    if isinstance(seq, int) and seq > last_seq:
                        await ws.send_json({"type": "deliberation_event", "event": event})
                        last_seq = seq
                try:
                    detail = service.detail(deliberation_id)
                    graph = service.safe_workflow_graph(deliberation_id)
                except DeliberationError:
                    break
                graph_key = json.dumps(graph, ensure_ascii=False, sort_keys=True)
                status_changed = detail.get("status") != last_status
                if status_changed or graph_key != last_graph_key or _ws_terminal(detail):
                    await ws.send_json(
                        {
                            "type": "deliberation_snapshot",
                            "workspace": str(ws_path),
                            "deliberation": detail,
                            "workflow": graph,
                            "events": read_safe_events(
                                service.store,
                                deliberation_id,
                                limit=200,
                                include_workflow_node_events=True,
                            ),
                        }
                    )
                    last_status = detail.get("status")
                    last_graph_key = graph_key
                if _ws_terminal(detail):
                    return
        except DeliberationError as exc:
            try:
                await ws.send_json({"type": "deliberation_error", **exc.to_dict(), "status": exc.code})
                await ws.close(code=1008)
            except Exception:  # noqa: BLE001
                return
        except WebSocketDisconnect:
            return
        except Exception as exc:  # noqa: BLE001
            try:
                await ws.send_json(
                    {"type": "deliberation_error", "error_code": "internal_error", "message": str(exc)}
                )
                await ws.close(code=1011)
            except Exception:  # noqa: BLE001
                return

    return manager


__all__ = ["WebDeliberationManager", "register_deliberation_routes"]
