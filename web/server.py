# web/server.py
"""FastAPI web server for asterwynd: chat UI + debug UI via WebSocket."""
import asyncio
import base64
import binascii
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from agent.commands import CommandContext, build_default_slash_command_registry
from agent.config import (
    AsterwyndConfig,
    load_sidecar_workspaces,
    workspaces_sidecar_path,
)
from agent.skills import SkillRuntime
from fastapi import FastAPI, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from agent.session import is_internal_session_id, visible_sessions
from web.debug_hook import debug_enabled
from web.team import RoomEventBus, TeamService
from web.session import (
    ConnectionHandle,
    SessionManager,
    build_pending_interaction_payloads,
    route_interaction_message,
)

logger = logging.getLogger("asterwynd.web.server")

STATIC_DIR = Path(__file__).parent / "static"
BRAND_ASSETS_DIR = Path(__file__).parent.parent / "docs" / "assets"
_INDEX_HTML_CACHE: str | None = None

# register_workspace 错误码中属于服务端（OS）失败的部分 → HTTP 500，其余路径
# 校验类错误 → HTTP 400。
_SERVER_SIDE_WORKSPACE_ERRORS = frozenset(
    {"workspace_create_failed", "workspace_persist_failed"}
)


def _read_index_html() -> str:
    """读取 index.html 内容，带内存缓存避免每次请求读盘。"""
    global _INDEX_HTML_CACHE
    if _INDEX_HTML_CACHE is None:
        html_path = STATIC_DIR / "index.html"
        _INDEX_HTML_CACHE = html_path.read_text(encoding="utf-8") if html_path.exists() else ""
    return _INDEX_HTML_CACHE


async def bind_workflow_graph_channel(ws: WebSocket, session) -> None:
    """把一条 ws 连接接到 session 的 workflow 图事件通道（Q1/Q2/Q9）。

    两件事，顺序不能反：

    1. **先补发再绑定转发**：补发的是注册表里的当前态（重连前的图），绑定后到达的
       是新的迁移事件。反过来的话，补发期间产生的新快照会被旧快照覆盖。
    2. ``rebind`` 让 forwarder 之后的推送走这条连接（重连后旧连接已断）。
    """
    from web.session import build_workflow_resume_payloads

    forwarder = getattr(session, "graph_forwarder", None)
    manager = getattr(session.agent, "subagent_manager", None)
    if manager is None:
        return
    if forwarder is not None:
        for payload in build_workflow_resume_payloads(
            manager, session_id=session.session_id
        ):
            try:
                await ws.send_json(payload)
            except Exception:  # noqa: BLE001 - 补发尽力而为，不影响连接
                logger.debug("workflow resume push failed", exc_info=True)
                break
        forwarder.rebind(ws.send_json)


async def bind_pending_interaction_channel(
    ws: WebSocket, session, handle: ConnectionHandle
) -> ConnectionHandle:
    """重连补发仍 pending 的交互卡片，并把本连接绑到 session 事件出口（D4）。

    顺序钉死为 ``session_resumed → session_history → 补发卡片 → workflow 快照``
    （``websocket_endpoint`` 里按此调用）：``session_history`` 会让前端整体重绘
    消息区，补发排在它之前会被清掉。钉死顺序（而非「先后皆可」）才能让服务端测试
    用事件类型序列断言锁住这个不变量（调研 finding 5 的竞态教训）。

    先 attach 再补发：补发期间如果有新事件（例如用户同时在另一个 tab 作答），
    本连接也能收到终态。补发尽力而为，单条失败不影响后续与连接本身。
    """
    session.event_channel.attach(handle)
    for payload in build_pending_interaction_payloads(session):
        try:
            await ws.send_json(payload)
        except Exception:  # noqa: BLE001 - 补发尽力而为，不影响连接
            logger.debug("pending interaction replay failed", exc_info=True)
            break
    return handle


async def _room_handshake(
    lock: asyncio.Lock,
    *,
    build_payload,
    subscribe,
    send_raw,
    unsubscribe,
):
    """房间 WS 握手：持锁构造快照 → 订阅 → 发首帧。

    订阅后的事件广播走 ``send``（同一把锁），因此会等待首帧发送完成；构造快照与
    订阅之间没有 await，订阅前发生的事件已经反映在快照里。握手失败时清理订阅。
    抽成独立函数是为了让「快照必须首帧」这条顺序不变量能被确定性单测。
    """
    token = None
    await lock.acquire()
    try:
        payload = build_payload()
        token = subscribe()
        await send_raw(payload)
        return token
    except Exception:
        if token is not None:
            unsubscribe(token)
        raise
    finally:
        lock.release()


def create_app(
    llm,
    mode: str | None = None,
    config: AsterwyndConfig | None = None,
    resume: str | None = None,
    workspace_root: Path | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    config = config or AsterwyndConfig()
    resolved_mode = mode or config.agent.default_mode.value
    app = FastAPI(title="Asterwynd · Asterwynd Web UI", version="0.1.0")
    app.state.resume_session_id = resume
    # 有效 workspace 集合（issue #117 D4）：主 workspace + 配置/侧车中存在路径。
    # 侧车文件（hub「+ 添加」写入）与 yaml 的 web.workspaces 合并后统一过滤：
    # 不存在或不可解析的路径打 warning 并从有效集合排除。
    primary_workspace = (workspace_root or Path.cwd()).resolve()
    sidecar_path = workspaces_sidecar_path(
        config.path.parent if config.path else Path.cwd()
    )
    allowed_workspaces: list[Path] = []
    for ws in [*config.web.workspaces, *load_sidecar_workspaces(sidecar_path)]:
        resolved = ws.resolve() if isinstance(ws, Path) else Path(str(ws)).resolve()
        if resolved == primary_workspace or resolved in allowed_workspaces:
            continue
        if resolved.exists():
            allowed_workspaces.append(resolved)
        else:
            logger.warning("web.workspaces 路径不存在，已排除: %s", resolved)
    session_manager = SessionManager(
        debug_enabled=debug_enabled(),
        mode=resolved_mode,
        config=config,
        workspace_root=workspace_root,
        allowed_workspaces=allowed_workspaces,
        sidecar_path=sidecar_path,
    )
    app.state.session_manager = session_manager
    # 群聊板块（change web-agent-group-chat）：房间级事件总线 + 内部会话工厂 +
    # 人设/房间 CRUD 与级联。``agent/team`` 的编排器通过注入的 runner/resolver
    # 驱动 web 会话，agent 层不反向 import web（Decision 4）。
    room_bus = RoomEventBus()

    async def _team_event_sink(event_type: str, data: dict) -> None:
        room_id = str(data.get("room_id") or "")
        if room_id:
            await room_bus.broadcast(room_id, {"type": event_type, "data": data})

    team_service = TeamService(
        manager=session_manager,
        llm=llm,
        config=config,
        cost_ledger=session_manager.cost_ledger,
        event_sink=_team_event_sink,
    )
    app.state.team_service = team_service
    app.state.room_bus = room_bus
    # Deliberation Web entry (issue #357): disabled by default, loopback/auth
    # bounded, per-workspace allowlist + concurrency/rate limits; read-only
    # report views only (no approve/apply/merge routes).
    from web.deliberation import register_deliberation_routes

    deliberation_manager = register_deliberation_routes(
        app, session_manager=session_manager, config=config
    )
    app.state.deliberation_manager = deliberation_manager

    # Mount static files at /static
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    if BRAND_ASSETS_DIR.exists():
        app.mount("/assets", StaticFiles(directory=str(BRAND_ASSETS_DIR)), name="assets")

    @app.get("/", response_class=HTMLResponse)
    async def chat_page():
        html = _read_index_html()
        if not html:
            return HTMLResponse("<h1>index.html not found</h1>", status_code=404)
        return HTMLResponse(html)

    @app.get("/resume", response_class=HTMLResponse)
    async def resume_page():
        """显式恢复入口：返回 Chat 页面 HTML，前端配合 ``?session=<id>`` 恢复。

        桌面端与移动端共用同一页面（无额外依赖）。
        """
        html = _read_index_html()
        if not html:
            return HTMLResponse("<h1>index.html not found</h1>", status_code=404)
        return HTMLResponse(html)

    @app.get("/debug", response_class=HTMLResponse)
    async def debug_page():
        if not debug_enabled():
            return JSONResponse({"error": "Debug mode disabled"}, status_code=404)
        html = _read_index_html()
        if not html:
            return HTMLResponse("<h1>index.html not found</h1>", status_code=404)
        return HTMLResponse(html)

    @app.get("/api/debug-status")
    async def debug_status():
        return {"enabled": debug_enabled()}

    @app.get("/api/sessions/{session_id}/timeline")
    async def session_timeline(session_id: str):
        """Return a session's tool-call timeline (durations desc + bar widths).

        Gated by debug mode, matching the ``/debug`` view that hosts the
        Timeline panel: tool arguments are execution detail only shown when
        ``ASTERWYND_DEBUG`` is enabled.
        """
        from web.session import build_timeline_payload

        if not debug_enabled():
            return JSONResponse({"error": "Debug mode disabled"}, status_code=404)
        session = session_manager.get_session(session_id)
        if not session:
            return JSONResponse({"error": "session not found"}, status_code=404)
        return build_timeline_payload(session)

    @app.get(
        "/api/sessions/{session_id}/workflows/{workflow_id}/nodes/{node_id}/transcript"
    )
    async def node_transcript(
        session_id: str,
        workflow_id: str,
        node_id: str,
        limit: int = 50,
        offset: int = 0,
        subagent_id: str | None = None,
        run_id: str | None = None,
    ):
        """节点的**只读** transcript（change ``enhance-workflow-graph-ux``，D4/M3）。

        三态 union（``single``/``candidates``/``none``）由
        ``build_node_transcript_payload`` 按**节点类型**决定。

        为什么是新的 HTTP 路由而不是复用 ``InspectSubagentTranscript``：后者是
        **LLM 面工具**（``Tool`` 子类、要 permission、走 AgentLoop 工具注册与协议）。
        Web 要用它得绕开工具协议直接调 manager——不如直接暴露一个只读 HTTP 接口；
        两者底层复用同一个 ``SubAgentManager.inspect_transcript()``，不复制逻辑。

        ``subagent_id``（+``run_id``）是**候选项下钻**的入口：foreach 容器在
        manager 里是 N 条 ``(workflow_id, node_id)`` 相同的 session，只能由调用方
        指名要哪一个；不传时按节点类型返回容器形态（三态 union）。

        session 校验是**内存口径**（与 ``/api/sessions/{id}/timeline`` 同）：
        ``session_manager.get_session`` 只查内存字典，冷会话/进程重启后一律 404。
        """
        from web.session import build_node_transcript_payload

        session = session_manager.get_session(session_id)
        if not session:
            return JSONResponse({"error": "session not found"}, status_code=404)
        manager = session.agent.subagent_manager
        scheduler = manager.get_workflow(workflow_id)
        if scheduler is None:
            return JSONResponse({"error": "workflow not found"}, status_code=404)
        try:
            payload = build_node_transcript_payload(
                manager, scheduler, node_id, limit=limit, offset=offset,
                subagent_id=subagent_id, run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001 - 只读接口绝不因投影失败而 500
            logger.debug("node transcript failed for %s/%s", workflow_id, node_id,
                         exc_info=True)
            return JSONResponse(
                {"error": f"{type(exc).__name__}: {exc}"}, status_code=500,
            )
        payload["workflow_id"] = workflow_id
        payload["session_id"] = session_id
        return JSONResponse(payload)

    @app.get("/api/sessions/{session_id}/tool-result/{tool_call_id}")
    async def session_tool_result(session_id: str, tool_call_id: str):
        """按 ``tool_call_id`` 取回一条工具结果的**最新全文**（change tool-result-lifecycle，D12）。

        Chat 的 Expand 按钮按需回读：``tool_result`` 事件默认只发预览 + ``tool_call_id``，
        用户展开时才来这里取全文（消息已被替换为预览 + ref 时按 ref 从落盘件读回）。

        只读接口：session 内存口径校验（与 ``/api/sessions/{id}/timeline`` 同），
        找不到 / ref 不可解析 ⇒ 明确 ``missing`` + ``reason``，前端如实展示「全文不可用」。
        """
        from web.session import resolve_tool_result

        session = session_manager.get_session(session_id)
        if not session:
            return JSONResponse({"error": "session not found"}, status_code=404)
        payload = resolve_tool_result(session, tool_call_id, session.workspace_root)
        payload["session_id"] = session_id
        return JSONResponse(payload)

    @app.get("/api/slash-commands")
    async def slash_commands():
        command_registry = build_default_slash_command_registry(
            SkillRuntime.from_roots(config.skills.roots)
        )
        return {"commands": command_registry.catalog()}

    def _workspace_entries() -> list[dict]:
        """Hub workspace 列表投影（GET /api/workspaces 与 POST 复用）。

        ``exists`` 反映运行期目录状态（集合在 create_app 解析，注册路径即时加入）；
        ``session_count`` 为该 workspace store 下的已保存会话数，SHALL NOT 计入
        内部会话（人设单聊 / 群内会话）——否则 hub 的 workspace 卡片显示「会话数」
        与同一页面的列表长度自相矛盾。
        """
        entries = []
        for ws, is_primary in session_manager.list_workspaces():
            try:
                session_count = len(
                    visible_sessions(session_manager._store_for(ws).list_sessions())
                )
            except Exception:
                session_count = 0
            entries.append({
                "path": str(ws),
                "is_primary": is_primary,
                "exists": ws.exists(),
                "session_count": session_count,
            })
        return entries

    @app.get("/api/workspaces")
    async def api_workspaces():
        """Hub workspace 列表（issue #117 D1）：主 workspace 置顶 + allowlist + 侧车。"""
        return {"workspaces": _workspace_entries()}

    @app.post("/api/workspaces")
    async def api_add_workspace(payload: dict):
        """新增 workspace 路径（hub「+ 添加」），写入侧车文件并同进程立即生效。

        请求体 ``{"path": "<绝对路径>"}``；路径不存在 → mkdir -p 建出来。校验失败
        → 400 + 结构化 ``error``；建目录/写侧车等 OS 失败 → 500。成功返回新
        workspace 与重算后的完整列表（``workspaces``），前端一次刷新即可。
        """
        raw_path = payload.get("path")
        try:
            registration = session_manager.register_workspace(
                raw_path if isinstance(raw_path, str) else ""
            )
        except ValueError as exc:
            code = str(exc)
            status = 500 if code in _SERVER_SIDE_WORKSPACE_ERRORS else 400
            return JSONResponse({"error": code}, status_code=status)
        return {
            "workspace": str(registration.path),
            "created": registration.created,
            "persisted": registration.persisted,
            "workspaces": _workspace_entries(),
        }

    @app.get("/api/sessions")
    async def api_sessions(workspace: str | None = None):
        """Hub 会话列表：复用 ``SessionStore.list_sessions()`` 元数据。

        缺省 workspace 用主 workspace；workspace 不在有效集合或路径不存在 →
        HTTP 403 + 结构化错误。

        内部会话（人设单聊 ``persona-*`` / 群内会话 ``room-*``）SHALL NOT 出现在
        该列表里；过滤按 **id 前缀**判定、不读会话快照，故内部会话快照损坏时也
        不会泄漏进列表。
        """
        try:
            ws = session_manager.resolve_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        sessions = visible_sessions(session_manager._store_for(ws).list_sessions())
        return {"workspace": str(ws), "sessions": sessions}

    @app.delete("/api/sessions/{session_id}")
    async def api_delete_session(session_id: str, workspace: str | None = None):
        """删除会话（issue #117 D1）：内存 + 指定 workspace store 的磁盘快照。

        workspace 必须显式传入（冷会话无内存 workspace_root 可查）；缺省 →
        400；未授权 → 403。畸形 session_id 由 SessionStore._validate_session_id
        拒绝 → 400（design review I4）。

        内部会话（人设单聊 / 群内会话）SHALL NOT 可经本接口删除——它们的底座由
        人设/房间接口的级联清理（Decision 15）。否则「不可直接删除」的反面（正当
        删除路径）会失去唯一入口，且删除后 roster 的稳定映射变悬空。
        """
        if not workspace:
            return JSONResponse({"error": "missing_workspace"}, status_code=400)
        try:
            ws = session_manager.resolve_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        if is_internal_session_id(session_id):
            return JSONResponse(
                {"error": "internal_session_protected", "session_id": session_id},
                status_code=403,
            )
        try:
            session_manager.remove_session(session_id, workspace=ws)
        except ValueError:
            return JSONResponse({"error": "invalid_session_id"}, status_code=400)
        return {"deleted": True, "session_id": session_id, "workspace": str(ws)}

    @app.post("/api/upload-image")
    async def upload_image(request: dict):
        """接收 base64 图片，写入 .asterwynd/uploads/，返回 file_path 和 data_url"""
        from agent.uploads import create_image_message, MAX_UPLOAD_SIZE
        data_url = request.get("data_url", "")
        if not data_url:
            return JSONResponse({"error": "missing data_url"}, status_code=400)
        if not isinstance(data_url, str) or not data_url.startswith("data:image/"):
            return JSONResponse({"error": "invalid data_url"}, status_code=400)
        if len(data_url) > MAX_UPLOAD_SIZE * 2:
            return JSONResponse({"error": "data_url too large"}, status_code=400)
        try:
            image_block = create_image_message(data_url)
            return {
                "file_path": image_block.file_path,
                "url": image_block.image_url.url,
            }
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except Exception as e:
            logger.exception("Upload failed")
            return JSONResponse({"error": "internal error"}, status_code=500)

    @app.post("/api/uploads")
    async def upload_file(file: UploadFile):
        """接收 multipart 图片上传，写入 .asterwynd/uploads/，返回 upload_id。"""
        from agent.uploads import MAX_UPLOAD_SIZE, save_upload_bytes

        mime = (file.content_type or "").lower()
        if not mime.startswith("image/"):
            return JSONResponse({"error": "invalid image type"}, status_code=400)
        try:
            data = await file.read(MAX_UPLOAD_SIZE + 1)
            if len(data) > MAX_UPLOAD_SIZE:
                return JSONResponse({"error": "image too large"}, status_code=400)
            file_path = save_upload_bytes(data, mime)
            return {
                "upload_id": Path(file_path).name,
                "file_path": file_path,
                "mime": mime,
                "size": len(data),
            }
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except Exception:
            logger.exception("Upload failed")
            return JSONResponse({"error": "internal error"}, status_code=500)

    # ------------------------------------------------------------------
    # 群聊板块（change web-agent-group-chat）
    # ------------------------------------------------------------------

    def _team_workspace(workspace: str | None):
        """统一 workspace 校验：非法 → 抛 ValueError('workspace_not_allowed')。"""
        return session_manager.resolve_workspace(workspace)

    # ------------------------------------------------------------------
    # Supervisor / Bot / Thread (Super-agent S2 — lazy import only)
    # ------------------------------------------------------------------
    supervisor_services: dict[str, object] = {}
    app.state.supervisor_services = supervisor_services
    trigger_runtimes: dict[str, object] = {}
    trigger_locks: dict[str, asyncio.Lock] = {}
    app.state.trigger_runtimes = trigger_runtimes
    app.state.trigger_locks = trigger_locks

    def _supervisor_enabled() -> bool:
        settings = getattr(config, "supervisor", None)
        return bool(settings and settings.enabled)

    def _supervisor_service(ws_path: Path):
        if not _supervisor_enabled():
            raise ValueError("supervisor_disabled")
        key = str(Path(ws_path).resolve())
        service = supervisor_services.get(key)
        if service is None:
            from agent.supervisor.service import SupervisorService

            service = SupervisorService(
                workspace_root=Path(key),
                llm=llm,
                config=config,
                cost_ledger=session_manager.cost_ledger,
            )
            supervisor_services[key] = service
        return service

    def _supervisor_disabled_response():
        return JSONResponse(
            {"error": "supervisor_disabled", "message": "set supervisor.enabled: true"},
            status_code=403,
        )

    def _bot_payload(bot, service=None) -> dict:
        payload = {
            "id": bot.id,
            "name": bot.name,
            "persona": bot.persona,
            "system_prompt": bot.system_prompt,
            "created_at": bot.created_at,
            "updated_at": bot.updated_at,
            "session_id": f"bot-{bot.id}",
            "status": "idle",
            "thread_count": 0,
            "active_threads": 0,
            "queued_threads": 0,
            "latest_thread": None,
            "memory_count": 0,
        }
        if service is None:
            return payload
        try:
            threads = service.threads.list_threads(bot_id=bot.id)
            activities = [service.thread_activity(t) for t in threads]
            active_threads = sum(1 for item in activities if item.get("running"))
            queued_threads = sum(
                1 for item in activities if int(item.get("inbox_size") or 0) > 0
            )
            if active_threads:
                status = "working"
            elif queued_threads:
                status = "queued"
            else:
                status = "idle"
            latest_thread = None
            if threads:
                latest_thread = {
                    "id": threads[0].id,
                    "goal": threads[0].goal,
                    "status": threads[0].status,
                    "updated_at": threads[0].updated_at,
                }
            payload.update(
                {
                    "status": status,
                    "thread_count": len(threads),
                    "active_threads": active_threads,
                    "queued_threads": queued_threads,
                    "latest_thread": latest_thread,
                }
            )
        except Exception:  # noqa: BLE001 - derived display fields must not break bots API
            logger.warning("Derived bot thread fields failed bot_id=%s", bot.id, exc_info=True)
        try:
            payload["memory_count"] = len(service.bot_memory(bot.id).load_entries())
        except Exception:  # noqa: BLE001 - memory count is display-only
            logger.warning("Derived bot memory_count failed bot_id=%s", bot.id, exc_info=True)
        return payload

    def _bot_memory_payload(service, bot_id: str) -> dict:
        entries = []
        total = 0
        truncated = False
        try:
            raw_entries = sorted(
                service.bot_memory(bot_id).load_entries(), key=lambda e: e.name
            )
            total = len(raw_entries)
            truncated = total > 100
            for entry in raw_entries[:100]:
                body = entry.body or ""
                preview = body[:400] + ("…" if len(body) > 400 else "")
                entries.append(
                    {
                        "name": entry.name,
                        "description": entry.description,
                        "type": entry.type,
                        "importance": entry.importance,
                        "created_at": (
                            entry.created_at.isoformat() if entry.created_at else None
                        ),
                        "last_accessed_at": (
                            entry.last_accessed_at.isoformat()
                            if entry.last_accessed_at
                            else None
                        ),
                        "body_preview": preview,
                    }
                )
        except Exception:  # noqa: BLE001 - memory read is display-only
            logger.warning("Bot memory payload failed bot_id=%s", bot_id, exc_info=True)
        return {
            "dir": f".asterwynd/supervisor/bots/{bot_id}/memory",
            "count": total,
            "entries": entries,
            "entries_truncated": truncated,
            "context_sources": ["BotIdentity", "MemoryIndex", "ThreadDigest"],
            "injection": {
                "context_builder": True,
                "memory_index": True,
                "scope": "bot_session_only",
            },
            "note": (
                "Bot home memory 注入 Bot 级会话（/chat）；"
                "Thread/Worker 派发不注入 Bot home memory"
            ),
        }

    def _supervisor_overview_payload(service=None) -> dict:
        from agent.supervisor.tools import ROUTER_TOOL_NAMES

        settings = getattr(config, "supervisor", None)
        subagents = getattr(config, "subagents", None)
        agent_cfg = getattr(config, "agent", None)
        default_mode = getattr(agent_cfg, "default_mode", None)
        worker_mode = getattr(default_mode, "value", default_mode) or "build"
        return {
            "enabled": True,
            "read_only": True,
            "router_model": getattr(settings, "router_model", "") if settings else "",
            "router_max_iterations": getattr(settings, "router_max_iterations", 8)
            if settings
            else 8,
            "summary_chars": getattr(settings, "summary_chars", 100) if settings else 100,
            "max_inbox_items": getattr(settings, "max_inbox_items", 20)
            if settings
            else 20,
            "tool_whitelist": list(ROUTER_TOOL_NAMES),
            "fast_path": [
                "thread_id",
                "/thread <id>",
                "@thread:<id>",
                "rule",
                "dedupe",
                "actor_suppression",
            ],
            "worker_license": {
                "max_active": getattr(subagents, "max_active", 5),
                "max_queued_runs": getattr(subagents, "max_queued_runs", 20),
                "max_depth": getattr(subagents, "max_depth", 3),
            },
            "worker_inbox_enabled": bool(
                getattr(
                    getattr(service, "subagent_manager", None),
                    "worker_inbox_enabled",
                    True,
                )
            ),
            "worker_mode": worker_mode,
        }

    def _utc_iso_from_epoch(value) -> str | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
            except (OverflowError, OSError, ValueError):
                return None
        return str(value) if value not in (None, "") else None

    def _traces_dir(ws_path: Path) -> Path | None:
        base = Path(ws_path).resolve()
        asterwynd_dir = base / ".asterwynd"
        traces_dir = asterwynd_dir / "traces"
        if asterwynd_dir.is_symlink() or traces_dir.is_symlink():
            return None
        try:
            resolved = traces_dir.resolve()
            resolved.relative_to(base)
        except (OSError, ValueError):
            return None
        if not resolved.is_dir():
            return None
        return resolved

    def _trace_summary_from_data(run_id: str, data: dict, path: Path) -> dict:
        steps = data.get("steps") if isinstance(data.get("steps"), list) else []
        status = "unknown"
        duration = data.get("duration_seconds")
        for step in reversed(steps):
            if isinstance(step, dict) and step.get("type") == "completion":
                step_data = step.get("data") if isinstance(step.get("data"), dict) else {}
                status = str(step_data.get("status") or "unknown")
                if not isinstance(duration, (int, float)) and isinstance(
                    step_data.get("duration_seconds"), (int, float)
                ):
                    duration = step_data.get("duration_seconds")
                break
        if not isinstance(duration, (int, float)):
            duration = 0
        try:
            stat = path.stat()
            mtime = stat.st_mtime
            size_bytes = stat.st_size
        except OSError:
            mtime = 0.0
            size_bytes = 0
        return {
            "run_id": run_id,
            "trace_ref": f".asterwynd/traces/{run_id}.json",
            "task_id": data.get("task_id"),
            "session_id": data.get("session_id"),
            "mode": data.get("mode"),
            "status": status,
            "duration_seconds": duration,
            "step_count": len(steps),
            "updated_at": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
            "size_bytes": size_bytes,
        }

    @app.get("/api/supervisor/bots")
    async def api_supervisor_bots(workspace: str | None = None):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        service = _supervisor_service(ws_path)
        return {
            "workspace": str(ws_path),
            "bots": [_bot_payload(b, service) for b in service.list_bots()],
        }

    @app.post("/api/supervisor/bots")
    async def api_supervisor_create_bot(payload: dict):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(payload.get("workspace"))
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        service = _supervisor_service(ws_path)
        try:
            bot = service.create_bot(
                name=str(payload.get("name") or ""),
                persona=str(payload.get("persona") or ""),
                system_prompt=str(payload.get("system_prompt") or ""),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return {"bot": _bot_payload(bot, service), "workspace": str(ws_path)}

    @app.get("/api/supervisor/bots/{bot_id}")
    async def api_supervisor_get_bot(bot_id: str, workspace: str | None = None):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        service = _supervisor_service(ws_path)
        bot = service.get_bot(bot_id)
        if bot is None:
            return JSONResponse({"error": "unknown_bot", "bot_id": bot_id}, status_code=404)
        return {
            "bot": _bot_payload(bot, service),
            "workspace": str(ws_path),
            "memory": _bot_memory_payload(service, bot_id),
            "supervisor": _supervisor_overview_payload(service),
        }

    @app.post("/api/supervisor/bots/{bot_id}/chat")
    async def api_supervisor_bot_chat(bot_id: str, payload: dict):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(payload.get("workspace"))
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        service = _supervisor_service(ws_path)
        text = str(payload.get("message") or payload.get("content") or "").strip()
        if not text:
            return JSONResponse({"error": "empty_message"}, status_code=400)
        try:
            result = await service.bot_chat(
                bot_id, text, source=str(payload.get("source") or "user")
            )
        except KeyError:
            return JSONResponse({"error": "unknown_bot", "bot_id": bot_id}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            from agent.cost_tracker import DailyBudgetExceeded

            if isinstance(exc, DailyBudgetExceeded):
                return JSONResponse(
                    {"error": exc.code, "reason": exc.to_dict(), "message": str(exc)},
                    status_code=400,
                )
            logger.exception("Supervisor bot chat failed")
            return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
        return result

    @app.post("/api/supervisor/bots/{bot_id}/messages")
    async def api_supervisor_bot_message(bot_id: str, payload: dict):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(payload.get("workspace"))
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        service = _supervisor_service(ws_path)
        text = str(payload.get("message") or payload.get("content") or "").strip()
        if not text:
            return JSONResponse({"error": "empty_message"}, status_code=400)
        try:
            result = await service.send_message(
                bot_id,
                text,
                source=str(payload.get("source") or "user"),
                thread_id=payload.get("thread_id") or None,
                dedupe_key=payload.get("dedupe_key") or None,
                actor_run_id=payload.get("actor_run_id") or None,
                explicit_action=payload.get("explicit_action") or None,
                wait=bool(payload.get("wait", False)),
                timeout_s=payload.get("timeout_s"),
            )
        except KeyError:
            return JSONResponse({"error": "unknown_bot", "bot_id": bot_id}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return result

    @app.get("/api/supervisor/threads")
    async def api_supervisor_threads(
        bot_id: str | None = None, workspace: str | None = None, limit: int = 20
    ):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        service = _supervisor_service(ws_path)
        return service.list_threads_payload(bot_id=bot_id, limit=limit)

    @app.get("/api/supervisor/threads/{thread_id}")
    async def api_supervisor_thread(thread_id: str, workspace: str | None = None, limit: int = 24):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        service = _supervisor_service(ws_path)
        try:
            return service.read_thread_payload(thread_id, limit=limit)
        except KeyError:
            return JSONResponse({"error": "unknown_thread", "thread_id": thread_id}, status_code=404)

    @app.get("/api/supervisor/cost")
    async def api_supervisor_cost(workspace: str | None = None):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        service = _supervisor_service(ws_path)
        ledger = service.cost_ledger
        snapshot = ledger.daily_budget_snapshot()
        remaining = snapshot.get("remaining_usd")
        budget_exceeded = bool(
            snapshot.get("enforced")
            and remaining is not None
            and float(remaining) <= 0
        )
        entries = list(ledger.entries_for_day(snapshot.get("date")))
        recent = []
        for entry in reversed(entries[-10:]):
            if not isinstance(entry, dict):
                continue
            recent.append(
                {
                    "ts": entry.get("ts"),
                    "model": entry.get("model"),
                    "session_id": entry.get("session_id"),
                    "phase": entry.get("phase"),
                    "tool_name": entry.get("tool_name"),
                    "input_tokens": entry.get("input_tokens", 0),
                    "output_tokens": entry.get("output_tokens", 0),
                    "cost": entry.get("cost"),
                    "cost_cached": entry.get("cost_cached"),
                    "cost_known": entry.get("cost_known", True),
                    "cache_read_tokens": entry.get("cache_read_tokens", 0),
                    "cache_write_tokens": entry.get("cache_write_tokens", 0),
                }
            )
        return {
            "workspace": str(ws_path),
            "snapshot": snapshot,
            "budget_exceeded": budget_exceeded,
            "recent": recent,
        }

    @app.get("/api/supervisor/triggers/status")
    async def api_supervisor_triggers_status(workspace: str | None = None):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        from agent.triggers.self_write import SelfWriteRegistry
        from agent.triggers.sources import describe_triggers_config
        from agent.triggers.store import TriggerStateStore

        triggers_cfg = getattr(config, "triggers", None)
        described = describe_triggers_config(triggers_cfg) if triggers_cfg else {}
        store = TriggerStateStore(ws_path)
        evidence = store.read_evidence()
        evidence_total = len(evidence)
        error_statuses = {"error", "router_error", "queue_full", "budget_exceeded"}
        error_summaries = {"error", "queue_full", "rejected"}
        error_count = sum(
            1
            for record in evidence
            if isinstance(record, dict)
            and (
                record.get("summary") in error_summaries
                or record.get("status") in error_statuses
            )
        )
        sources = []
        for src in described.get("sources", []):
            item = dict(src)
            source_id = str(item.get("id") or "")
            state = store.read_source_state(source_id) if source_id else {}
            kind = item.get("type")
            if kind == "cron":
                pending_raw = state.get("pending")
                pending_list = (
                    [str(x) for x in pending_raw]
                    if isinstance(pending_raw, list)
                    else []
                )
                state_summary = {
                    "version": state.get("version"),
                    "mode": state.get("mode"),
                    "last_evaluated": state.get("last_evaluated")
                    or state.get("last_bucket"),
                    "last_bucket": state.get("last_bucket"),
                    "pending": len(pending_list),
                    "pending_buckets": pending_list[:20],
                }
                pending_count = len(pending_list)
            elif kind == "fs":
                files = state.get("files")
                try:
                    seq_value = int(state.get("seq") or 0)
                except (TypeError, ValueError):
                    seq_value = 0
                state_summary = {
                    "initialized": bool(state.get("initialized")),
                    "tracked_files": len(files) if isinstance(files, dict) else 0,
                    "seq": seq_value,
                }
                pending_count = 0
            else:
                state_summary = {}
                pending_count = 0
            last_ts = None
            for record in evidence:
                if not isinstance(record, dict):
                    continue
                if str(record.get("source_id") or "") != source_id:
                    continue
                ts = record.get("ts")
                if ts and (last_ts is None or str(ts) > str(last_ts)):
                    last_ts = str(ts)
            item["state"] = state_summary
            item["last_triggered_at"] = last_ts
            item["pending"] = pending_count
            sources.append(item)
        registry = SelfWriteRegistry(ws_path)
        raw_writes = registry.entries()
        normalized_writes = []
        for entry in raw_writes:
            if not isinstance(entry, dict):
                continue
            normalized_writes.append(
                {
                    "relative_path": entry.get("relative_path"),
                    "sha256": entry.get("sha256"),
                    "size": entry.get("size"),
                    "tool": entry.get("tool"),
                    "actor_run_id": entry.get("actor_run_id"),
                    "recorded_at": _utc_iso_from_epoch(entry.get("recorded_at")),
                }
            )
        normalized_writes.sort(
            key=lambda item: item.get("recorded_at") or "", reverse=True
        )
        return {
            "workspace": str(ws_path),
            "enabled": bool(getattr(triggers_cfg, "enabled", False)),
            "config": described,
            "sources": sources,
            "rules": list(described.get("rules", [])),
            "self_writes": {
                "count": len(normalized_writes),
                "entries": normalized_writes[:10],
            },
            "recent_evidence": evidence[-20:],
            "evidence_total": evidence_total,
            "error_count": error_count,
            "last_evidence": evidence[-1] if evidence else None,
        }

    @app.post("/api/supervisor/triggers/run-once")
    async def api_supervisor_triggers_run_once(payload: dict):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(payload.get("workspace"))
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        triggers_cfg = getattr(config, "triggers", None)
        if not (triggers_cfg and getattr(triggers_cfg, "enabled", False)):
            return JSONResponse(
                {
                    "error": "triggers_disabled",
                    "message": "set triggers.enabled: true",
                },
                status_code=400,
            )
        service = _supervisor_service(ws_path)
        key = str(Path(ws_path).resolve())
        lock = trigger_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            trigger_locks[key] = lock
        async with lock:
            runtime = trigger_runtimes.get(key)
            if runtime is None:
                from agent.triggers.runtime import TriggerRuntime

                try:
                    runtime = TriggerRuntime(service, config=triggers_cfg)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Trigger runtime init failed", exc_info=True)
                    return JSONResponse(
                        {"error": "trigger_runtime_error", "message": str(exc)},
                        status_code=400,
                    )
                trigger_runtimes[key] = runtime
            try:
                result = await runtime.run_once(
                    source=payload.get("source") or None,
                    wait=bool(payload.get("wait", False)),
                    timeout_s=payload.get("timeout_s"),
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Supervisor trigger run-once failed")
                return JSONResponse(
                    {"error": type(exc).__name__, "message": str(exc)},
                    status_code=500,
                )
        return {"workspace": str(ws_path), **result}

    @app.get("/api/supervisor/traces")
    async def api_supervisor_traces(
        workspace: str | None = None,
        bot_id: str | None = None,
        limit: int = 20,
    ):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        service = _supervisor_service(ws_path)
        if bot_id:
            if service.get_bot(bot_id) is None:
                return JSONResponse({"error": "unknown_bot", "bot_id": bot_id}, status_code=404)
        from web.session_trace import run_trace_path

        threads = service.threads.list_threads(bot_id=bot_id) if bot_id else service.threads.list_threads()
        run_to_thread: dict[str, str] = {}
        for thread in threads:
            worker = thread.worker or {}
            run_ids = list(worker.get("run_ids") or [])
            if worker.get("run_id"):
                run_ids.append(worker.get("run_id"))
            for rid in run_ids:
                if rid:
                    run_to_thread.setdefault(str(rid), thread.id)
            for ref in worker.get("trace_refs") or []:
                name = Path(str(ref)).name
                if name.endswith(".json"):
                    run_to_thread.setdefault(name[:-5], thread.id)
        allowed_runs = set(run_to_thread) if bot_id else None
        traces_dir = _traces_dir(ws_path)
        summaries: list[dict] = []
        if traces_dir is not None:
            try:
                children = sorted(traces_dir.iterdir())
            except OSError:
                children = []
            for child in children:
                if not child.name.endswith(".json"):
                    continue
                if child.is_symlink() or not child.is_file():
                    continue
                run_id = child.name[:-5]
                try:
                    safe_path = run_trace_path(ws_path, run_id)
                except ValueError:
                    continue
                if safe_path.is_symlink() or not safe_path.is_file():
                    continue
                if allowed_runs is not None and run_id not in allowed_runs:
                    continue
                try:
                    data = json.loads(child.read_text(encoding="utf-8"))
                except (OSError, ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                summary = _trace_summary_from_data(run_id, data, child)
                summary["thread_id"] = run_to_thread.get(run_id)
                summaries.append(summary)
        summaries.sort(key=lambda item: (item.get("updated_at") or "", item["run_id"]), reverse=True)
        matched_total = len(summaries)
        try:
            bounded = max(1, min(int(limit or 20), 100))
        except (TypeError, ValueError):
            bounded = 20
        selected = summaries[:bounded]
        return {
            "workspace": str(ws_path),
            "traces": selected,
            "count": len(selected),
            "matched_total": matched_total,
            "truncated": matched_total > len(selected),
        }

    @app.get("/api/supervisor/traces/{run_id}")
    async def api_supervisor_trace(run_id: str, workspace: str | None = None):
        if not _supervisor_enabled():
            return _supervisor_disabled_response()
        try:
            ws_path = session_manager.resolve_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        from web.session_trace import RUN_ID_RE, run_trace_path

        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            return JSONResponse(
                {"error": "invalid_run_id", "run_id": run_id}, status_code=400
            )
        base = Path(ws_path).resolve()
        asterwynd_dir = base / ".asterwynd"
        traces_dir = asterwynd_dir / "traces"
        if asterwynd_dir.is_symlink() or traces_dir.is_symlink():
            return JSONResponse(
                {"error": "invalid_run_id", "run_id": run_id}, status_code=400
            )
        raw_target = traces_dir / f"{run_id}.json"
        if raw_target.is_symlink():
            return JSONResponse(
                {"error": "invalid_run_id", "run_id": run_id}, status_code=400
            )
        try:
            target = run_trace_path(ws_path, run_id)
        except ValueError:
            return JSONResponse(
                {"error": "invalid_run_id", "run_id": run_id}, status_code=400
            )
        if target.is_symlink():
            return JSONResponse(
                {"error": "invalid_run_id", "run_id": run_id}, status_code=400
            )
        if not target.is_file():
            return JSONResponse(
                {"error": "trace_not_found", "run_id": run_id}, status_code=404
            )
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JSONResponse(
                {"error": "trace_corrupt", "run_id": run_id}, status_code=500
            )
        except OSError:
            return JSONResponse(
                {"error": "trace_not_found", "run_id": run_id}, status_code=404
            )
        if not isinstance(data, dict):
            return JSONResponse(
                {"error": "trace_corrupt", "run_id": run_id}, status_code=500
            )
        return {
            "workspace": str(ws_path),
            "run_id": run_id,
            "trace_ref": f".asterwynd/traces/{run_id}.json",
            "trace": data,
        }

    def _persona_payload(persona) -> dict:
        return {
            "id": persona.id,
            "name": persona.name,
            "role": persona.role,
            "instructions": persona.instructions,
            "model": persona.model,
            "mode": persona.mode,
            "chat_session_id": persona.chat_session_id,
        }

    def _room_payload(room) -> dict:
        return {
            "id": room.id,
            "name": room.name,
            "members": list(room.members),
            "admin": room.admin,
            "notice": room.notice,
            "reply_mode": room.reply_mode,
        }

    def _team_state(ws_path) -> dict:
        return {
            "workspace": str(ws_path),
            "personas": [_persona_payload(p) for p in team_service.list_personas(ws_path)],
            "main_bot_ids": team_service.main_bot_ids(ws_path),
            "rooms": [_room_payload(r) for r in team_service.list_rooms(ws_path)],
        }

    @app.get("/api/team")
    async def api_team_state(workspace: str | None = None):
        """群聊板块总览：人设（roster）+ Chief + 房间。"""
        try:
            ws_path = _team_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        return _team_state(ws_path)

    @app.post("/api/team/personas")
    async def api_create_persona(payload: dict):
        try:
            ws_path = _team_workspace(payload.get("workspace"))
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        try:
            persona = team_service.create_persona(
                ws_path,
                name=str(payload.get("name") or ""),
                role=str(payload.get("role") or ""),
                instructions=str(payload.get("instructions") or ""),
                model=str(payload.get("model") or ""),
                main_bot=bool(payload.get("main_bot")),
                mode=payload.get("mode"),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return {"persona": _persona_payload(persona), **_team_state(ws_path)}

    @app.patch("/api/team/personas/{persona_id}")
    async def api_update_persona(persona_id: str, payload: dict):
        try:
            ws_path = _team_workspace(payload.get("workspace"))
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        fields = {k: payload[k] for k in
                  ("name", "role", "instructions", "model", "mode", "main_bot")
                  if k in payload}
        try:
            persona = team_service.update_persona(ws_path, persona_id, **fields)
        except KeyError:
            return JSONResponse({"error": "unknown_persona"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return {"persona": _persona_payload(persona), **_team_state(ws_path)}

    @app.delete("/api/team/personas/{persona_id}")
    async def api_delete_persona(persona_id: str, workspace: str | None = None):
        """删除人设（级联：单聊底座 + 全部记忆 scope + 各群成员身份与群内底座）。"""
        if not workspace:
            return JSONResponse({"error": "missing_workspace"}, status_code=400)
        try:
            ws_path = _team_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        result = await team_service.delete_persona(ws_path, persona_id)
        return {**result, **_team_state(ws_path)}

    @app.get("/api/team/personas/{persona_id}/chat")
    async def api_persona_chat(persona_id: str, workspace: str | None = None):
        """进入某人设单聊：确保底座存在并返回其会话 id（前端按普通 Chat 打开）。"""
        try:
            ws_path = _team_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        try:
            session_id = await team_service.ensure_persona_chat_session(ws_path, persona_id)
        except KeyError:
            return JSONResponse({"error": "unknown_persona"}, status_code=404)
        return {"session_id": session_id, "workspace": str(ws_path)}

    @app.post("/api/team/rooms")
    async def api_create_room(payload: dict):
        try:
            ws_path = _team_workspace(payload.get("workspace"))
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        try:
            room = team_service.create_room(
                ws_path,
                name=str(payload.get("name") or ""),
                members=[str(m) for m in (payload.get("members") or [])],
                admin=payload.get("admin") or None,
                notice=str(payload.get("notice") or ""),
                created_by=payload.get("created_by") or None,
                reply_mode=payload.get("reply_mode"),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return {"room": _room_payload(room), **_team_state(ws_path)}

    @app.patch("/api/team/rooms/{room_id}")
    async def api_update_room(room_id: str, payload: dict):
        try:
            ws_path = _team_workspace(payload.get("workspace"))
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        fields = {k: payload[k] for k in
                  ("name", "notice", "admin", "members", "reply_mode") if k in payload}
        try:
            room = team_service.update_room(ws_path, room_id, **fields)
        except KeyError:
            return JSONResponse({"error": "unknown_room"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return {"room": _room_payload(room), **_team_state(ws_path)}

    @app.delete("/api/team/rooms/{room_id}")
    async def api_delete_room(room_id: str, workspace: str | None = None):
        if not workspace:
            return JSONResponse({"error": "missing_workspace"}, status_code=400)
        try:
            ws_path = _team_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        result = await team_service.delete_room(ws_path, room_id)
        return {**result, **_team_state(ws_path)}

    @app.get("/api/team/rooms/{room_id}/timeline")
    async def api_room_timeline(room_id: str, workspace: str | None = None):
        """房间日志（群时间线的**权威**有序数据）：重连后据此还原。"""
        try:
            ws_path = _team_workspace(workspace)
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        room = team_service.get_room(ws_path, room_id)
        if room is None:
            return JSONResponse({"error": "unknown_room"}, status_code=404)
        return {
            "room": _room_payload(room),
            "members": team_service.room_members(ws_path, room_id),
            "timeline": team_service.room_timeline(ws_path, room_id),
        }

    @app.post("/api/team/rooms/{room_id}/messages")
    async def api_room_message(room_id: str, payload: dict):
        """发一条群消息并**等待本轮结束**（HTTP 语义；实时流走房间级 WS）。"""
        try:
            ws_path = _team_workspace(payload.get("workspace"))
        except ValueError:
            return JSONResponse({"error": "workspace_not_allowed"}, status_code=403)
        text = str(payload.get("content") or "").strip()
        if not text:
            return JSONResponse({"error": "empty_message"}, status_code=400)
        try:
            result = await team_service.submit_room_message(ws_path, room_id, text)
        except KeyError:
            return JSONResponse({"error": "unknown_room"}, status_code=404)
        return {
            "room_id": result.room_id,
            "queued": result.queued,
            "termination": result.termination,
            "limit": result.limit,
            "timeline": team_service.room_timeline(ws_path, room_id),
        }

    @app.websocket("/ws/room/{room_id}")
    async def room_websocket(ws: WebSocket, room_id: str):
        """房间级 WS：订阅该房间的成员输出（现有 WS 路由按 session 绑定，不适用）。"""
        await ws.accept()
        requested_workspace = str(ws.query_params.get("workspace", "")).strip()
        try:
            ws_path = session_manager.resolve_workspace(requested_workspace or None)
        except ValueError:
            await ws.send_json({"error": "workspace_not_allowed"})
            await ws.close()
            return
        room = team_service.get_room(ws_path, room_id)
        if room is None:
            await ws.send_json({"error": "unknown_room"})
            await ws.close()
            return

        orchestrator = team_service.team_for(ws_path).orchestrator
        # 每连接发送锁：快照必须首帧，且订阅后的广播不能与 pong/快照并发写同一 WS。
        send_lock = asyncio.Lock()

        async def send(payload: dict) -> None:
            async with send_lock:
                await ws.send_json(payload)

        rounds: set[asyncio.Task] = set()
        token = None
        try:
            def _build_room_state() -> dict:
                member_statuses, status_seq = orchestrator.status_snapshot(room_id)
                return {
                    "type": "room_state",
                    "data": {
                        "workspace": str(ws_path),
                        "room": _room_payload(room),
                        "members": team_service.room_members(ws_path, room_id),
                        "timeline": team_service.room_timeline(ws_path, room_id),
                        "round_active": orchestrator.is_round_active(room_id),
                        "member_statuses": member_statuses,
                        "status_seq": status_seq,
                    },
                }

            token = await _room_handshake(
                send_lock,
                build_payload=_build_room_state,
                subscribe=lambda: room_bus.subscribe(room_id, send),
                send_raw=ws.send_json,
                unsubscribe=lambda t: room_bus.unsubscribe(room_id, t),
            )

            while True:
                try:
                    raw = await ws.receive_json()
                except RuntimeError:
                    logger.info("room websocket already disconnected: %s", room_id)
                    break
                except (json.JSONDecodeError, UnicodeDecodeError, KeyError) as exc:
                    # 畸形帧 ≠ 断连（与会话级 WS 同口径）：``receive_json`` 对非 JSON
                    # 文本帧抛 ``JSONDecodeError``，那不是「连接没了」。混为一谈会把
                    # 仍然活着的连接整条摘掉，此后该房间的实时输出全丢。
                    logger.info("ignoring malformed frame from client: %s", exc)
                    continue
                if not isinstance(raw, dict):
                    continue
                msg_type = raw.get("type")
                if msg_type == "chat":
                    text = str(raw.get("content") or "").strip()
                    if not text:
                        continue
                    # 轮次在后台跑：本连接继续收消息（轮次中到达的消息会排队进本轮）。
                    task = asyncio.create_task(
                        team_service.submit_room_message(ws_path, room_id, text)
                    )
                    rounds.add(task)
                    task.add_done_callback(rounds.discard)
                elif msg_type == "ping":
                    await send({"type": "pong"})
        except WebSocketDisconnect:
            logger.info("room websocket disconnected: %s", room_id)
        except Exception:  # noqa: BLE001 - 连接层异常不冒泡成 500
            logger.debug("room websocket error for %s", room_id, exc_info=True)
        finally:
            if token is not None:
                room_bus.unsubscribe(room_id, token)
            for task in list(rounds):
                if not task.done():
                    task.cancel()

    @app.websocket("/ws/{session_id}")
    async def websocket_endpoint(ws: WebSocket, session_id: str):
        await ws.accept()
        upload_buffers: dict[str, dict] = {}
        query = ws.query_params
        requested_mode = str(query.get("mode", "")).strip()
        requested_workspace = str(query.get("workspace", "")).strip()
        # /ws/new 带显式参数（mode 或 workspace）→ 跳过 --resume 拦截直接新建
        # （issue #117 grill R2/Q8）；仅裸 /ws/new 保留 --resume 语义。
        has_explicit_new_params = session_id == "new" and bool(requested_mode or requested_workspace)
        # 恢复路径的 workspace 参数先校验（issue #117 R1/Q7）：非法 → error 后关闭。
        resume_workspace: Path | None = None
        if requested_workspace:
            try:
                resume_workspace = session_manager.resolve_workspace(requested_workspace)
            except ValueError:
                await ws.send_json({"error": "workspace_not_allowed"})
                await ws.close()
                return

        session = session_manager.get_session(session_id)
        if session is None and is_internal_session_id(session_id):
            # 内部会话必须经群聊服务构造（人设记忆接线 + pending 降级 + 会话上限），
            # 通用 resume 路径会把它落成**半接线**形态（无记忆、无降级）。
            try:
                await team_service.adopt_internal_session(
                    session_id, resume_workspace or requested_workspace,
                )
            except Exception:  # noqa: BLE001 - 恢复失败退化为「按普通会话新建」
                logger.exception("恢复内部会话失败: %s", session_id)
            session = session_manager.get_session(session_id)
        if session is None:
            # /ws/new 是默认入口：若 CLI 传了 --resume 且无显式新建参数，则用
            # resume 目标；其他 session id 直接用该 id 尝试恢复。
            resume_target = (
                session_id if session_id != "new" else app.state.resume_session_id
            )
            if has_explicit_new_params:
                resume_target = None
            if resume_target:
                session = await session_manager.resume_session_async(
                    resume_target, llm, workspace=resume_workspace,
                )

        if session is None:
            # 新建：校验 mode / workspace（issue #117 D2）。
            create_mode: str | None = None
            create_workspace: Path | None = None
            if requested_mode:
                try:
                    from agent.run_config import parse_agent_mode
                    parse_agent_mode(requested_mode)
                    create_mode = requested_mode
                except ValueError:
                    await ws.send_json({"error": "invalid_mode"})
                    await ws.close()
                    return
            if requested_workspace:
                create_workspace = resume_workspace
            session = await session_manager.create_session_async(
                llm,
                mode=create_mode,
                workspace_root=create_workspace,
            )
            await ws.send_json({
                "type": "session_created",
                "session_id": session.session_id,
                "mode": session.current_mode,
                "workspace": str(session.workspace_root) if session.workspace_root else None,
            })
        else:
            from web.session import build_history_payload

            await ws.send_json({
                "type": "session_resumed",
                "session_id": session.session_id,
                "mode": session.current_mode,
                "workspace": str(session.workspace_root) if session.workspace_root else None,
            })
            await ws.send_json(build_history_payload(session))

        # pending 交互通道接线（change ``web-reconnect-pending-interaction``，D3/D4）：
        # 把本连接绑到 session 级事件出口并补发仍 pending 的提问/审批卡片。补发
        # **必须排在 session_history 之后**（上面已发），否则会被前端整体重绘清掉。
        handle = ConnectionHandle(ws.send_json, label=session_id)
        await bind_pending_interaction_channel(ws, session, handle)

        # workflow 图通道接线（change ``workflow-graph-visualization``，Q1/Q2/Q9）：
        # 1) 把本连接的 ``ws_send`` 绑到 session 级 forwarder——重连命中的是同一个
        #    ``AgentSession``（``resume_session_async`` 内存命中直接复用），所以
        #    forwarder 也是同一个，后台 workflow 的快照不会因为重连而丢；
        # 2) 从 manager 注册表补发「当前 running + 最近 5 张终态」的图快照
        #    （按 ``started`` 过滤掉仅 Declare 未启动的图）。
        await bind_workflow_graph_channel(ws, session)

        try:
            while True:
                try:
                    raw = await ws.receive_json()
                except RuntimeError:
                    # run 期间的断连帧由 session 级接收任务消费掉；run 跑完后主循环
                    # 再调 ``receive_json`` 时 Starlette 会抛 ``RuntimeError: Cannot
                    # call "receive" once a disconnect message has been received``。
                    # 本 change 把「断连后 run 继续跑完」变成正常路径，这条异常因此
                    # 成为常见情形——与 WebSocketDisconnect 同义（连接已经没了）。
                    # 作用域**只包住这一行**：循环体（run_session / slash command /
                    # set_mode）里的 RuntimeError 是真 bug，不能被静默当成断连吞掉。
                    logger.info(f"WebSocket already disconnected: {session_id}")
                    break
                msg_type = raw.get("type")

                if msg_type == "chat":
                    user_text = raw.get("content", "").strip()
                    images = raw.get("images") or []
                    if not user_text and not images:
                        continue

                    command_context = CommandContext(
                        agent=session.agent,
                        messages=session.messages,
                        session_id=session.session_id,
                        provider=llm.__class__.__name__,
                        model=str(getattr(llm, "model", "default")),
                    )
                    command_registry = build_default_slash_command_registry(
                        getattr(session.agent, "skill_runtime", None)
                    )
                    command_result = await command_registry.try_execute(
                        user_text,
                        command_context,
                    )
                    if command_result is not None:
                        await ws.send_json({
                            "type": "command_result",
                            "data": {
                                "message": command_result.message,
                                "metadata": command_result.metadata,
                                "continue_session": command_result.continue_session,
                            },
                        })
                        if command_result.metadata.get("run_agent"):
                            skill_runtime = getattr(session.agent, "skill_runtime", None)
                            skill_name = command_result.metadata.get("skill_name")
                            agent_input = str(
                                command_result.metadata.get("agent_input") or ""
                            ).strip()
                            if not agent_input:
                                agent_input = user_text
                            # Only queue skill activation when this command-triggered
                            # run will actually start; a rejected command must not
                            # leak activation into a later follow-up run (change
                            # supervisor-s0-seams ADV-2). No await occurs between
                            # this check and run_session acquiring the lock.
                            if not session.run_lock.locked() and skill_runtime is not None and skill_name:
                                skill_runtime.queue_activation(
                                    str(skill_name),
                                    source=str(
                                        command_result.metadata.get(
                                            "activation_source",
                                            "slash_command",
                                        )
                                    ),
                                )
                            await session_manager.run_session(
                                session,
                                agent_input,
                                ws_receive=ws.receive_json,
                                handle=handle,
                                allow_queue=False,
                            )
                            continue
                        await ws.send_json({
                            "type": "done",
                            "data": {
                                "content": command_result.message,
                                "stop_reason": "command",
                            },
                        })
                        if not command_result.continue_session:
                            await ws.close()
                            break
                        continue

                    images = raw.get("images") or []
                    try:
                        await session_manager.run_session(
                            session, user_text,
                            ws_receive=ws.receive_json,
                            images=images,
                            handle=handle,
                        )
                    except ValueError as exc:
                        await ws.send_json({
                            "type": "error",
                            "data": {"message": f"ValueError: {exc}"},
                        })

                elif msg_type == "image_upload_start":
                    from agent.uploads import MAX_UPLOAD_SIZE

                    client_upload_id = str(raw.get("client_upload_id", "")).strip()
                    mime = str(raw.get("mime", "")).strip().lower()
                    if not client_upload_id:
                        await ws.send_json({
                            "type": "image_upload_error",
                            "data": {"client_upload_id": client_upload_id, "message": "missing client_upload_id"},
                        })
                        continue
                    raw_total_chars = raw.get("total_chars")
                    try:
                        if raw_total_chars is None or isinstance(raw_total_chars, bool):
                            raise ValueError
                        total_chars = int(raw_total_chars)
                    except (TypeError, ValueError):
                        await ws.send_json({
                            "type": "image_upload_error",
                            "data": {"client_upload_id": client_upload_id, "message": "invalid image size"},
                        })
                        continue
                    if total_chars < 0:
                        await ws.send_json({
                            "type": "image_upload_error",
                            "data": {"client_upload_id": client_upload_id, "message": "invalid image size"},
                        })
                        continue
                    if not mime.startswith("image/"):
                        await ws.send_json({
                            "type": "image_upload_error",
                            "data": {"client_upload_id": client_upload_id, "message": "invalid image type"},
                        })
                        continue
                    if total_chars > MAX_UPLOAD_SIZE * 2:
                        await ws.send_json({
                            "type": "image_upload_error",
                            "data": {"client_upload_id": client_upload_id, "message": "image too large"},
                        })
                        continue
                    upload_buffers[client_upload_id] = {
                        "mime": mime,
                        "chunks": [],
                        "received_chars": 0,
                    }
                    await ws.send_json({
                        "type": "image_upload_started",
                        "data": {"client_upload_id": client_upload_id},
                    })

                elif msg_type == "image_upload_chunk":
                    from agent.uploads import MAX_UPLOAD_SIZE

                    client_upload_id = str(raw.get("client_upload_id", "")).strip()
                    chunk = str(raw.get("chunk", ""))
                    upload = upload_buffers.get(client_upload_id)
                    if upload is None:
                        await ws.send_json({
                            "type": "image_upload_error",
                            "data": {"client_upload_id": client_upload_id, "message": "upload not started"},
                        })
                        continue
                    upload["chunks"].append(chunk)
                    upload["received_chars"] += len(chunk)
                    if upload["received_chars"] > MAX_UPLOAD_SIZE * 2:
                        upload_buffers.pop(client_upload_id, None)
                        await ws.send_json({
                            "type": "image_upload_error",
                            "data": {"client_upload_id": client_upload_id, "message": "image too large"},
                        })
                        continue
                    await ws.send_json({
                        "type": "image_upload_chunk_ack",
                        "data": {
                            "client_upload_id": client_upload_id,
                            "index": raw.get("index"),
                        },
                    })

                elif msg_type == "image_upload_finish":
                    from agent.uploads import save_upload_bytes

                    client_upload_id = str(raw.get("client_upload_id", "")).strip()
                    upload = upload_buffers.pop(client_upload_id, None)
                    if upload is None:
                        await ws.send_json({
                            "type": "image_upload_error",
                            "data": {"client_upload_id": client_upload_id, "message": "upload not started"},
                        })
                        continue
                    try:
                        data = base64.b64decode("".join(upload["chunks"]), validate=True)
                        file_path = save_upload_bytes(data, upload["mime"])
                    except (binascii.Error, ValueError) as exc:
                        await ws.send_json({
                            "type": "image_upload_error",
                            "data": {"client_upload_id": client_upload_id, "message": str(exc)},
                        })
                        continue
                    await ws.send_json({
                        "type": "image_upload_complete",
                        "data": {
                            "client_upload_id": client_upload_id,
                            "upload_id": Path(file_path).name,
                            "file_path": file_path,
                            "mime": upload["mime"],
                            "size": len(data),
                        },
                    })

                elif msg_type in {"approval_response", "user_answer"}:
                    # Q3：run 不在时也走与 run 内一致的路径——被接受的决定广播给所有
                    # 连接（只回提交者会让其他连接的卡片永远停在 pending），被拒绝的
                    # 回执只回提交者（见 ``_deliver_interaction_receipt``）。
                    await route_interaction_message(
                        session, raw, session.event_channel, handle=handle
                    )

                elif msg_type == "cancel_workflow":
                    # G18/D11：取消一张正在跑的图。走 WS 而非新 HTTP 路由——handler
                    # 手里有 ``session``，``get_workflow`` 直接拿到 scheduler；且
                    # ``cancel()`` 内部 ``ensure_future`` 需要的 running loop 是 WS
                    # 天然满足的（HTTP 还要重做内存口径的 session 校验）。
                    #
                    # 与既有 ``{"type": "cancel"}`` 的边界：那个只让待审批失败、run
                    # 照跑（见 ``web/session.py`` 的 ``fail_pending_interactions``），
                    # 本消息才真的停图。
                    workflow_id = str(raw.get("workflow_id", "")).strip()
                    workflow = session.agent.subagent_manager.get_workflow(workflow_id)
                    if workflow is None:
                        await ws.send_json({
                            "type": "error",
                            "data": {"message": f"unknown workflow: {workflow_id}"},
                        })
                        continue
                    result = workflow.cancel()
                    await ws.send_json({
                        "type": "workflow_cancelled",
                        "data": {"workflow_id": workflow_id, "result": result},
                    })

                elif msg_type == "reset":
                    if is_internal_session_id(session.session_id):
                        # 内部会话（人设单聊 / 群内会话）拒绝 reset：reset 会
                        # ``remove_session`` 掉底座快照并把 id 换成随机新值，
                        # roster 里「人设 → 单聊会话 id」的稳定映射随之悬空
                        # （Decision 8 的破坏性路径全保护）。
                        await ws.send_json({
                            "type": "error",
                            "data": {
                                "message": "internal session cannot be reset",
                                "code": "internal_session_protected",
                            },
                        })
                        continue
                    session.followup_queue.clear()
                    session.approval_handler.fail_pending("session reset")
                    session.question_handler.fail_pending("session reset")
                    # G18/D11：``reset`` 在 ``remove_session`` 之前必须**逐个 cancel**
                    # 在跑的图。图是 ``ensure_future(scheduler.run(spec))`` 起的后台
                    # 任务、``manager._workflows`` 永不注销——不 cancel 的话图继续跑、
                    # 继续烧预算，而 forwarder 已被 detach，用户彻底看不到也管不着。
                    # ``cancel()`` 对 ``declared`` 态不改状态（符合预期）。
                    reset_manager = session.agent.subagent_manager
                    for existing_id in list(reset_manager.list_workflows()):
                        existing = reset_manager.get_workflow(existing_id)
                        if existing is None:
                            continue
                        try:
                            existing.cancel()
                        except Exception:  # noqa: BLE001 - reset 不因单张图失败而中断
                            logger.debug("cancel on reset failed for %s", existing_id,
                                         exc_info=True)
                    # reset 保留原 workspace/mode（issue #117 grill R7/Q9），
                    # 替换会话用同 workspace + 同 mode 创建。
                    old_workspace = session.workspace_root
                    old_mode = session.current_mode
                    session_manager.remove_session(session.session_id)
                    session = await session_manager.create_session_async(
                        llm,
                        mode=old_mode,
                        workspace_root=old_workspace,
                    )
                    # 会话被换掉了，出口也换了一个：本连接必须重新绑到新 session 的
                    # ``event_channel``。``remove_session`` 的 ``detach_all()`` 已把本
                    # 句柄摘掉，不重绑的话此后 run 事件会广播给 0 条连接、定向发送也
                    # 因 detached 直接被拒——表现为 reset 之后整个会话彻底静默。
                    await bind_pending_interaction_channel(ws, session, handle)
                    # workflow 图出口是另一个 session 级通道，同样随会话被换掉了
                    # （``remove_session`` 会 detach 旧 forwarder，新 session 新建一个）。
                    # 只重绑 run 事件出口会让 reset 之后的图事件静默丢弃。新 session
                    # 没有图快照，补发天然为空。
                    await bind_workflow_graph_channel(ws, session)
                    await ws.send_json({
                        "type": "session_created",
                        "session_id": session.session_id,
                        "mode": session.current_mode,
                        "workspace": str(session.workspace_root) if session.workspace_root else None,
                    })

                elif msg_type == "set_mode":
                    requested_mode = str(raw.get("mode", "")).strip()
                    if not requested_mode:
                        await ws.send_json({
                            "type": "error",
                            "data": {"message": "ValueError: mode is required"},
                        })
                        continue
                    try:
                        transition = await session_manager.set_mode(session, requested_mode)
                    except Exception as exc:
                        await ws.send_json({
                            "type": "error",
                            "data": {"message": f"{type(exc).__name__}: {exc}"},
                        })
                        continue
                    await ws.send_json({"type": "mode_changed", "data": transition})

                elif msg_type == "ping":
                    await ws.send_json({"type": "pong"})

        except WebSocketDisconnect:
            logger.info(f"WebSocket disconnected: {session_id}")
        finally:
            # D3：断开只解绑这条连接——run 继续跑完，pending 保持有效（D2），
            # 重连后由 ``bind_pending_interaction_channel`` 补发并重新绑定。
            handle.detach()

    return app
