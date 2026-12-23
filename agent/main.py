#!/usr/bin/env python3
"""
Asterwynd CLI 入口模块

用法:
    asterwynd                         # 交互 REPL
    asterwynd run "你好"              # 单轮执行
    asterwynd web --port 8000         # Web UI
    asterwynd benchmark benchmarks/tasks --agent fake
"""
import asyncio
import inspect
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv
import platformdirs
import typer

load_dotenv()

from agent.approval import ApprovalHandler, CliApprovalHandler
from agent.question import FailClosedQuestionHandler as FailClosedQH, QuestionAnswer, Question
from agent.loop import AgentLoop
from agent.commands import CommandContext, build_default_slash_command_registry
from agent.commands.init import write_aster_md
from agent.config import ConfigError, ConfigOverrides, AsterwyndConfig, load_config
from agent.message import Message
from agent.openai_llm import OpenAILLM
from agent.anthropic_llm import AnthropicLLM
from agent.run_config import AgentMode, AgentRunConfig, ModePolicy, parse_agent_mode
from agent.result import RunResult, StopReason
from agent.cost_tracker import CostLedger, DailyBudgetExceeded, default_ledger_path
from agent.subagent.manager import SubAgentManager
from benchmarks.agent_runner import DEFAULT_TEMPLATE_PATTERN, WORKFLOW_MODES
from agent.tools.factory import build_default_tool_registry, build_sandbox_from_config
from agent.workspace_policy import WorkspacePolicy
from agent.background import BackgroundTaskManager
from agent.session import SessionSnapshot, SessionStore, visible_sessions
from agent.hooks.manager import HookManager
from agent.hooks.builtin import LoggingHook, TracingHook
from agent.hooks.builtin.token_budget import TokenBudgetHook
from agent.memory.manager import MemoryManager
from agent.memory.persistent import PersistentMemory
from agent.llm import LLM
from agent.mcp import build_mcp_manager
from agent.run_identity import new_run_id, new_session_id
from agent.skills import SkillRuntime
from agent.tool_result_display import summarize_tool_result
from agent.branding import BRAND_NAME, render_tui_banner

LOG_DIR = platformdirs.user_log_path("asterwynd")
LOG_FILE = LOG_DIR / f"asterwynd-{__import__('datetime').datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
_LOG_LEVEL = getattr(logging, os.environ.get("ASTERWYND_LOG_LEVEL", "INFO").upper(), logging.INFO)
logger = logging.getLogger("asterwynd.cli")


def _setup_logging() -> None:
    """Initialize logging. File handler degrades gracefully on read-only filesystems."""
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
        )
    except OSError:
        pass
    logging.basicConfig(
        level=_LOG_LEVEL,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=handlers,
    )

class CliQuestionHandler:
    """CLI question handler using stdin/stdout."""

    async def ask_question(self, question: Question) -> QuestionAnswer:
        import sys

        print(f"\n[Agent Question] {question.title}", file=sys.stderr)
        print(question.body, file=sys.stderr)
        if question.options:
            for i, opt in enumerate(question.options, 1):
                print(f"  {i}. {opt}", file=sys.stderr)
            answer = input("Your answer (number or text): ").strip()
        else:
            answer = input("Your answer: ").strip()
        return QuestionAnswer(question_id=question.question_id, answer=answer)


app = typer.Typer()


def build_llm(
    provider: str,
    model: Optional[str] = None,
    config: "AsterwyndConfig | None" = None,
) -> LLM:
    if model is None:
        model = os.environ.get("ASTERWYND_MODEL")
    kwargs = {}
    if model is not None:
        kwargs["model"] = model
    if provider == "anthropic":
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            typer.echo("Error: ANTHROPIC_API_KEY not set", err=True)
            raise SystemExit(1)
        base_url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
        llm = AnthropicLLM(api_key=api_key, base_url=base_url, **kwargs)
        llm.stream = _streaming_enabled()
        # reasoning 相关 beta 能力（issue #256 D2/D7b）：默认关，按配置开启。
        if config is not None:
            llm.enable_context_management = config.reasoning.context_management
            llm.enable_thinking_binding_controls = config.reasoning.thinking_binding_controls
        return llm
    elif provider == "openai":
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            typer.echo("Error: OPENAI_API_KEY not set", err=True)
            raise SystemExit(1)
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        llm = OpenAILLM(api_key=api_key, base_url=base_url, **kwargs)
        llm.stream = _streaming_enabled()
        return llm
    else:
        typer.echo(f"Error: Unknown provider: {provider}", err=True)
        raise SystemExit(1)


def _streaming_enabled() -> bool:
    value = os.environ.get("ASTERWYND_STREAMING", "enabled").strip().lower()
    return value not in {"0", "false", "off", "disabled", "no"}


def _normalize_user_mode(mode: str | AgentMode) -> str:
    if isinstance(mode, AgentMode):
        return mode.value
    try:
        return parse_agent_mode(mode).value
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise SystemExit(1) from exc


def _load_cli_config(
    config_path: Optional[Path],
    *,
    mode: str | None = None,
    benchmark_parallel: int | None = None,
    benchmark_timeout_seconds: int | None = None,
) -> AsterwyndConfig:
    try:
        return load_config(
            config_path=config_path,
            cli_overrides=ConfigOverrides(
                default_mode=mode,
                benchmark_parallel=benchmark_parallel,
                benchmark_timeout_seconds=benchmark_timeout_seconds,
            ),
        )
    except ConfigError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise SystemExit(1) from exc


def build_agent(
    model: Optional[str] = None,
    provider: str = "openai",
    mode: str | AgentMode = AgentMode.BUILD,
    config: AsterwyndConfig | None = None,
    approval_handler: ApprovalHandler | None = None,
    workspace_root: Path | None = None,
) -> AgentLoop:
    if config is not None and config.mcp.servers:
        raise RuntimeError("build_agent with MCP config requires build_agent_async")
    return _build_agent_core(
        model=model,
        provider=provider,
        mode=mode,
        config=config,
        approval_handler=approval_handler,
        mcp_manager=None,
        workspace_root=workspace_root,
    )


async def build_agent_async(
    model: Optional[str] = None,
    provider: str = "openai",
    mode: str | AgentMode = AgentMode.BUILD,
    config: AsterwyndConfig | None = None,
    approval_handler: ApprovalHandler | None = None,
    workspace_root: Path | None = None,
) -> AgentLoop:
    config = config or AsterwyndConfig()
    mcp_manager = await build_mcp_manager(config)
    return _build_agent_core(
        model=model,
        provider=provider,
        mode=mode,
        config=config,
        approval_handler=approval_handler,
        mcp_manager=mcp_manager,
        workspace_root=workspace_root,
    )


def _resolve_workspace(workspace: str | None) -> Path | None:
    if not workspace:
        return None
    p = Path(workspace).expanduser()
    if not p.is_absolute():
        typer.echo(f"Error: --workspace 必须是绝对路径: {workspace}", err=True)
        raise SystemExit(1)
    if not p.exists():
        typer.echo(f"Error: --workspace 路径不存在: {p}", err=True)
        raise SystemExit(1)
    return p.resolve()


def _sessions_root(workspace_root: Path) -> str:
    return str(workspace_root / ".asterwynd" / "sessions")


def _load_resume_snapshot(session_id: str, config: AsterwyndConfig | None = None,
                          workspace_root: Path | None = None) -> SessionSnapshot | None:
    root = workspace_root or Path.cwd()
    store = SessionStore(sessions_root=_sessions_root(root))
    snapshot = store.load(session_id)
    if snapshot is None:
        typer.echo(f"Error: Session {session_id} not found or cannot be restored.", err=True)
        raise SystemExit(1)
    return snapshot


def _build_agent_core(
    *,
    model: Optional[str] = None,
    provider: str = "openai",
    mode: str | AgentMode = AgentMode.BUILD,
    config: AsterwyndConfig | None = None,
    approval_handler: ApprovalHandler | None = None,
    mcp_manager=None,
    workspace_root: Path | None = None,
) -> AgentLoop:
    config = config or AsterwyndConfig()
    llm = build_llm(provider, model, config=config)
    run_config = AgentRunConfig(mode=parse_agent_mode(_normalize_user_mode(mode)))
    workspace_policy = WorkspacePolicy(
        workspace_root=workspace_root,
        command_denylist=config.tools.command_denylist,
        allowed_write_paths=config.tools.allowed_write_paths,
    )
    persistent_memory = PersistentMemory(
        workspace_policy.workspace_root,
        archive_after_days=config.memory.archive_after_days,
        recency_halflife_days=config.memory.recency_halflife_days,
        importance_default=config.memory.importance_default,
        summary_tokens=config.memory.summary_tokens,
        decay_interval_seconds=config.memory.decay_interval_seconds,
        decay_threshold=config.memory.decay_threshold,
    )

    try:
        sandbox = build_sandbox_from_config(config)
    except RuntimeError as exc:
        raise ConfigError(str(exc)) from exc

    cost_ledger = CostLedger(
        daily_usd_limit=config.cost_budget.daily_usd,
        reserve_usd_per_call=config.cost_budget.reserve_usd_per_call,
        ledger_path=default_ledger_path(),
    )
    registry = build_default_tool_registry(
        policy=workspace_policy,
        mode_policy=ModePolicy(
            run_config,
            deny_tools_by_mode=config.deny_tools_by_mode(),
            permission_profiles_by_mode=config.permission_profiles_by_mode(),
        ),
        ignore_patterns=config.tools.ignore_patterns,
        code_intelligence_config=config.tools.code_intelligence,
        web_search_config=config.tools.web_search,
        browser_config=config.tools.browser,
        mcp_manager=mcp_manager,
        persistent_memory=persistent_memory,
        selection_config=config.tools.selection,
        quality_config=config.tools.quality,
        memory_config=config.memory,
        read_output_config=config.tools.read,
        llm=llm,
        sandbox=sandbox,
        cost_ledger=cost_ledger,
    )

    hooks = HookManager([
        LoggingHook(verbose=False),
        TracingHook(),
        TokenBudgetHook(budget=80_000),
    ])

    memory = MemoryManager(max_tokens=80_000, cost_ledger=cost_ledger)
    subagent_manager = SubAgentManager(
        llm=llm,
        config=config,
        workspace_policy=workspace_policy,
        parent_mode=run_config.mode,
        cost_ledger=cost_ledger,
        sandbox=sandbox,
    )
    # Main-session-only deliberation tools: deployment/owner must explicitly
    # enable them; ordinary/restricted subagents never receive these tools.
    try:
        from agent.tools.builtin.deliberation import attach_deliberation_tools_if_enabled

        attach_deliberation_tools_if_enabled(
            registry,
            config=config,
            manager=subagent_manager,
            workspace_root=workspace_policy.workspace_root,
        )
    except Exception:  # noqa: BLE001 - entry disabled by default; don't break main loop
        logger.debug("deliberation tools were not attached", exc_info=True)
    skill_runtime = SkillRuntime.from_roots(config.skills.roots)

    background_manager = BackgroundTaskManager(sandbox=sandbox)
    session_store = SessionStore(
        sessions_root=_sessions_root(workspace_policy.workspace_root)
    )

    # Determine question handler: use CLI handler when approval is interactive CLI
    if isinstance(approval_handler, CliApprovalHandler) and approval_handler.interactive:
        question_handler_instance = CliQuestionHandler()
    else:
        question_handler_instance = FailClosedQH()

    return AgentLoop(
        llm=llm,
        tool_registry=registry,
        hooks=hooks,
        memory=memory,
        persistent_memory=persistent_memory,
        subagent_manager=subagent_manager,
        expose_subagent_tools=True,
        run_config=run_config,
        tool_result_display=config.tools.display,
        skill_runtime=skill_runtime,
        approval_handler=approval_handler,
        question_handler=question_handler_instance,
        mcp_manager=mcp_manager,
        background_manager=background_manager,
        session_store=session_store,
        cost_ledger=cost_ledger,
    )


@app.command()
def init(
    path: Optional[str] = typer.Option(None, "--path", help="目标目录（不指定则用当前工作目录）"),
):
    """在当前目录生成 ASTER.md 项目指令文件"""
    cwd = Path(path) if path else None
    try:
        msg = write_aster_md(cwd=cwd)
        typer.echo(msg)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise SystemExit(1)


@app.callback(invoke_without_command=True)
def callback(
    ctx: typer.Context,
    model: Optional[str] = typer.Option(None, "--model", help="使用的模型（不指定则用 provider 默认值）"),
    provider: str = typer.Option(
        os.environ.get("ASTERWYND_PROVIDER", "openai"), "--provider", help="LLM 提供商: openai / anthropic"
    ),
    max_iterations: Optional[int] = typer.Option(None, "--max-iterations", help="最大迭代次数（不指定则无上限）"),
    system: Optional[str] = typer.Option(None, "--system", help="系统提示"),
    mode: Optional[str] = typer.Option(None, "--mode", help="Agent mode: build / read_only / plan / bypass"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml 配置文件路径"),
    banner: bool = typer.Option(True, "--banner/--no-banner", help="交互模式是否显示启动 wordmark"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="主工作目录（绝对路径，支持 ~）"),
):
    """Asterwynd — 轻量级 AI Coding Agent"""
    _setup_logging()
    if ctx.invoked_subcommand is not None:
        return
    config = _load_cli_config(config_path, mode=mode)
    normalized_mode = config.agent.default_mode.value
    run_interactive(
        model,
        provider,
        max_iterations,
        system,
        initial_prompt=None,
        mode=normalized_mode,
        config=config,
        banner=banner,
        workspace_root=_resolve_workspace(workspace) if workspace else None,
    )


@app.command()
def run(
    prompt: str = typer.Argument(..., help="要发送给 agent 的提示"),
    model: Optional[str] = typer.Option(None, "--model", help="使用的模型（不指定则用 provider 默认值）"),
    provider: str = typer.Option(
        os.environ.get("ASTERWYND_PROVIDER", "openai"), "--provider", help="LLM 提供商: openai / anthropic"
    ),
    max_iterations: Optional[int] = typer.Option(None, "--max-iterations", help="最大迭代次数（不指定则无上限）"),
    system: Optional[str] = typer.Option(None, "--system", help="系统提示"),
    mode: Optional[str] = typer.Option(None, "--mode", help="Agent mode: build / read_only / plan / bypass"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml 配置文件路径"),
    resume: Optional[str] = typer.Option(None, "--resume", help="从指定 session_id 恢复会话"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="主工作目录（绝对路径，支持 ~）"),
):
    """单轮执行 Agent"""
    _setup_logging()
    config = _load_cli_config(config_path, mode=mode)
    normalized_mode = config.agent.default_mode.value
    workspace_root = _resolve_workspace(workspace) if workspace else None
    resume_snapshot = _load_resume_snapshot(resume, config, workspace_root=workspace_root) if resume else None
    run_single(prompt, model, provider, max_iterations, system, normalized_mode, config, resume_snapshot,
               workspace_root=workspace_root)


def run_single(
    prompt: str,
    model: Optional[str],
    provider: str,
    max_iterations: Optional[int],
    system: Optional[str],
    mode: str = "build",
    config: AsterwyndConfig | None = None,
    resume_snapshot: SessionSnapshot | None = None,
    workspace_root: Path | None = None,
):
    session_id = resume_snapshot.session_id if resume_snapshot else new_session_id()
    run_id = new_run_id()

    messages: list[Message] = []
    messages.append(Message(role="user", content=prompt))

    async def _run():
        if config and config.mcp.servers:
            agent = await build_agent_async(model, provider, mode, config=config, workspace_root=workspace_root)
        else:
            agent = build_agent(model, provider, mode, config=config, workspace_root=workspace_root)
        agent.max_iterations = max_iterations
        if system:
            agent._user_system_prompt = system
        typer.echo(f"Session ID: {session_id}")
        typer.echo(f"Run ID: {run_id}")
        if resume_snapshot:
            typer.echo(f"Resuming session: {session_id}")
        stream_state = {"streamed": False}
        result = await _run_agent_with_cli_streaming(
            agent,
            messages,
            stream_state,
            session_id=session_id,
            run_id=run_id,
            resume_snapshot=resume_snapshot,
        )
        _print_plan_document(agent)
        if not stream_state["streamed"]:
            typer.echo(f"\n【Agent】\n{result.content}")
        if result.tool_calls_made:
            typer.echo(f"\n【工具调用】{len(result.tool_calls_made)} 次")
            _print_tool_call_summaries(result, config)
        mcp_manager = getattr(agent, "mcp_manager", None)
        if mcp_manager is not None:
            await mcp_manager.aclose()
        return result

    asyncio.run(_run())


def run_interactive(
    model: Optional[str],
    provider: str,
    max_iterations: Optional[int],
    system: Optional[str],
    initial_prompt: Optional[str] = None,
    mode: str = "build",
    config: AsterwyndConfig | None = None,
    banner: bool = True,
    resume_snapshot: SessionSnapshot | None = None,
    workspace_root: Path | None = None,
):
    session_id = resume_snapshot.session_id if resume_snapshot else new_session_id()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    if config and config.mcp.servers:
        agent = loop.run_until_complete(build_agent_async(model, provider, mode, config=config, workspace_root=workspace_root))
    else:
        agent = build_agent(model, provider, mode, config=config, workspace_root=workspace_root)
    agent.approval_handler = CliApprovalHandler(interactive=True)
    resolved_model = getattr(agent.llm, "model", model or "default")

    if banner:
        typer.echo(render_tui_banner())
        typer.echo("")
    if resume_snapshot:
        typer.echo(f"{BRAND_NAME} 交互模式 - 已恢复会话 (输入 exit 退出)")
    else:
        typer.echo(f"{BRAND_NAME} 交互模式 (输入 exit 退出)")
    typer.echo(f"模型: {resolved_model} | 提供商: {provider} | Mode: {mode}\n")
    typer.echo(f"Session ID: {session_id}\n")
    agent.max_iterations = max_iterations
    if system:
        agent._user_system_prompt = system
    command_registry = build_default_slash_command_registry(
        getattr(agent, "skill_runtime", None)
    )

    messages: list[Message] = []

    stop_requested = False
    _resume_consumed = False

    async def _run_async():
        nonlocal _resume_consumed
        run_id = new_run_id()
        typer.echo(f"Run ID: {run_id}")
        stream_state = {"streamed": False}
        snap = None if _resume_consumed else resume_snapshot
        _resume_consumed = True
        result = await _run_agent_with_cli_streaming(
            agent,
            messages,
            stream_state,
            session_id=session_id,
            run_id=run_id,
            resume_snapshot=snap,
        )
        return result, stream_state

    def _handle_interactive_command(user_input: str) -> bool:
        nonlocal stop_requested
        command_context = CommandContext(
            agent=agent,
            messages=messages,
            session_id=session_id,
            provider=provider,
            model=str(resolved_model),
        )
        result = loop.run_until_complete(
            command_registry.try_execute(user_input, command_context)
        )
        if result is None:
            return False
        if result.message:
            typer.echo(result.message)
        if not result.continue_session:
            stop_requested = True
        if result.metadata.get("run_agent"):
            skill_runtime = getattr(agent, "skill_runtime", None)
            skill_name = result.metadata.get("skill_name")
            if skill_runtime is not None and skill_name:
                skill_runtime.queue_activation(
                    str(skill_name),
                    source=str(result.metadata.get("activation_source", "slash_command")),
                )
            agent_input = str(result.metadata.get("agent_input") or "").strip()
            if not agent_input:
                agent_input = user_input
            messages.append(Message(role="user", content=agent_input))
            run_result, stream_state = loop.run_until_complete(_run_async())
            _print_plan_document(agent)
            if not stream_state["streamed"]:
                typer.echo(f"\n【Agent】\n{run_result.content}\n")
            _print_tool_call_summaries(run_result, config)
        return True

    try:
        # 如果有初始 prompt，先跑一轮
        if initial_prompt:
            handled_initial = _handle_interactive_command(initial_prompt)
            if not handled_initial:
                messages.append(Message(role="user", content=initial_prompt))
                result, stream_state = loop.run_until_complete(_run_async())
                _print_plan_document(agent)
                if not stream_state["streamed"]:
                    typer.echo(f"\n【Agent】\n{result.content}\n")
                _print_tool_call_summaries(result, config)
            if stop_requested:
                return

        while True:
            try:
                user_input = input("【你】 ")
            except (KeyboardInterrupt, EOFError):
                typer.echo("\n再见！")
                break

            if user_input.strip().lower() in ("exit", "quit", "q"):
                typer.echo("再见！")
                break

            if _handle_interactive_command(user_input):
                if stop_requested:
                    break
                continue

            messages.append(Message(role="user", content=user_input))
            result, stream_state = loop.run_until_complete(_run_async())
            _print_plan_document(agent)
            if not stream_state["streamed"]:
                typer.echo(f"\n【Agent】\n{result.content}\n")
            _print_tool_call_summaries(result, config)
    finally:
        mcp_manager = getattr(agent, "mcp_manager", None)
        if mcp_manager is not None:
            loop.run_until_complete(mcp_manager.aclose())
        loop.close()


async def _run_agent_with_cli_streaming(
    agent: AgentLoop,
    messages: list[Message],
    stream_state: dict,
    *,
    session_id: str,
    run_id: str,
    resume_snapshot: SessionSnapshot | None = None,
):
    async def on_event(event_type: str, data: dict):
        if event_type == "assistant_delta":
            delta = data.get("delta")
            if delta:
                stream_state["streamed"] = True
                typer.echo(delta, nl=False)
        elif event_type == "assistant_stream_complete" and stream_state.get("streamed"):
            typer.echo("")
        elif event_type == "approval_request":
            typer.echo("\n【Approval Required】", err=True)
        elif event_type == "approval_response":
            status = data.get("status", "")
            typer.echo(f"【Approval】{status}", err=True)

    try:
        if "on_event" not in inspect.signature(agent.run).parameters:
            return await agent.run(messages, session_id=session_id, run_id=run_id)

        kwargs = dict(
            messages=messages,
            on_event=on_event,
            session_id=session_id,
            run_id=run_id,
        )
        if resume_snapshot is not None:
            kwargs["resume_snapshot"] = resume_snapshot
        return await agent.run(**kwargs)
    except DailyBudgetExceeded as exc:
        typer.echo(f"\n【预算拒绝】{exc}", err=True)
        return RunResult(
            content="",
            stop_reason=StopReason.ERROR,
            tool_calls_made=[],
            error=str(exc),
        )


def _print_plan_document(agent: AgentLoop) -> None:
    document = getattr(agent, "plan_document", None)
    if not isinstance(document, dict):
        return
    markdown = document.get("markdown")
    if not isinstance(markdown, str) or not markdown:
        return
    typer.echo(f"\n【Plan Document】\n{markdown}")


def _print_tool_call_summaries(result, config: AsterwyndConfig | None = None) -> None:
    if not result.tool_calls_made:
        return
    display_config = (config or AsterwyndConfig()).tools.display
    for index, tool_call in enumerate(result.tool_calls_made, start=1):
        tool_result = tool_call.result or ""
        summary = summarize_tool_result(tool_call.name, tool_result, display_config)
        header = f"{index}. {tool_call.name} ({summary.char_count} 字符, {summary.line_count} 行)"
        if summary.collapsed:
            typer.echo(f"\n{header} 摘要:")
            typer.echo(summary.preview)
            typer.echo("完整结果保留在本次运行的工具结果中；需要展开查看请使用 Web UI 或 benchmark trace。")
        else:
            typer.echo(f"\n{header}:")
            typer.echo(tool_result)


@app.command()
def web(
    port: int = typer.Option(8000, "--port", "-p", help="HTTP 端口"),
    host: str = typer.Option("127.0.0.1", "--host", help="绑定地址"),
    provider: str = typer.Option(
        os.environ.get("ASTERWYND_PROVIDER", "openai"), "--provider", help="LLM 提供商: openai / anthropic"
    ),
    model: Optional[str] = typer.Option(None, "--model", help="使用的模型"),
    mode: Optional[str] = typer.Option(None, "--mode", help="Agent mode: build / read_only / plan / bypass"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml 配置文件路径"),
    resume: Optional[str] = typer.Option(None, "--resume", help="从指定 session_id 恢复会话"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="主工作目录（绝对路径，支持 ~）"),
):
    """启动 Web UI 服务"""
    _setup_logging()
    import uvicorn
    from web.server import create_app
    from web.debug_hook import debug_enabled

    config = _load_cli_config(config_path, mode=mode)
    if host and getattr(config, "deliberation", None) is not None:
        import dataclasses as _dataclasses

        config = _dataclasses.replace(
            config,
            deliberation=_dataclasses.replace(
                config.deliberation,
                web=_dataclasses.replace(config.deliberation.web, host=host),
            ),
        )
    workspace_root = _resolve_workspace(workspace)
    normalized_mode = config.agent.default_mode.value
    debug_status = "enabled" if debug_enabled() else "disabled"
    display_host = "127.0.0.1" if host == "0.0.0.0" else host

    if resume:
        resume_snapshot = _load_resume_snapshot(resume, config, workspace_root=workspace_root)
        if resume_snapshot:
            normalized_mode = resume_snapshot.mode.value
            typer.echo(f"Resuming session: {resume}")

    llm = build_llm(provider, model, config=config)
    typer.echo(f"{BRAND_NAME} Web UI  →  http://{display_host}:{port}")
    typer.echo(f"Provider: {provider} | Model: {llm.model}")
    typer.echo(f"Mode: {normalized_mode}")
    if workspace_root is not None:
        typer.echo(f"Workspace: {workspace_root}")
    typer.echo(f"Debug mode: {debug_status}")
    app = create_app(llm, mode=normalized_mode, config=config, resume=resume, workspace_root=workspace_root)
    uvicorn.run(app, host=host, port=port, log_level="info")


@app.command()
def benchmark(
    tasks_dir: Path = typer.Argument(..., help="包含 benchmark task 子目录的目录"),
    agent: str = typer.Option("fake", "--agent", help="Runner: fake / shell / asterwynd / claude"),
    source_repo: Path = typer.Option(Path("."), "--source-repo", help="被测 git repo"),
    runs_dir: Path = typer.Option(Path("benchmarks/runs"), "--runs-dir", help="benchmark 输出目录"),
    provider: str = typer.Option(
        os.environ.get("ASTERWYND_PROVIDER", "openai"), "--provider", help="Asterwynd LLM provider"
    ),
    model: Optional[str] = typer.Option(None, "--model", help="Asterwynd 模型"),
    max_iterations: Optional[int] = typer.Option(None, "--max-iterations", help="最大迭代次数（不指定则无上限）"),
    mode: Optional[str] = typer.Option(None, "--mode", help="Agent mode: build / read_only / plan / bypass"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml 配置文件路径"),
    parallel: Optional[int] = typer.Option(None, "--parallel", help="benchmark 并发任务数"),
    timeout_seconds: Optional[int] = typer.Option(None, "--timeout-seconds", help="外部 agent 超时时间"),
    shell_command: Optional[str] = typer.Option(None, "--shell-command", help="shell runner 命令"),
    fake_edit_file: Optional[str] = typer.Option(None, "--fake-edit-file", help="fake runner 修改文件"),
    fake_old_string: Optional[str] = typer.Option(None, "--fake-old-string", help="fake runner old string"),
    fake_new_string: Optional[str] = typer.Option(None, "--fake-new-string", help="fake runner new string"),
    keep_worktrees: bool = typer.Option(False, "--keep-worktrees", help="保留任务 worktree 便于调试"),
    clone_cache_dir: Optional[Path] = typer.Option(None, "--clone-cache-dir", help="外部仓库裸克隆缓存目录"),
    repeat: int = typer.Option(1, "--repeat", min=1, help="重复运行次数，用于评测聚合；缺省 1 保持既有单次行为"),
    seeds: Optional[List[int]] = typer.Option(
        None,
        "--seeds",
        help="显式 seed 集合（可重复：--seeds 0 --seeds 1）；缺省推导为 0..N-1",
    ),
    temperature: float = typer.Option(
        0.2,
        "--temperature",
        help="采样温度（记录值；部分 provider 不承诺 seed 语义）",
    ),
    model_version: Optional[str] = typer.Option(
        None, "--model-version", help="模型版本（报告元组字段）"
    ),
    budget_cap: Optional[float] = typer.Option(
        None, "--budget-cap", help="单轮成本上限（USD）；缺省不设上限；0 或 --no-cap 取消；负数拒绝"
    ),
    no_cap: bool = typer.Option(False, "--no-cap", help="取消预算上限"),
    preflight_flag: bool = typer.Option(
        False, "--preflight", help="检查环境后退出（0=可跑、1=需 L1 降级、2=Docker 不可用）"
    ),
    workflow_mode: Optional[str] = typer.Option(
        None,
        "--workflow-mode",
        help="workflow 运行模式：template / dynamic-record / dynamic-replay（缺省不启用）",
    ),
    workflow_record: Optional[Path] = typer.Option(
        None,
        "--workflow-record",
        help="dynamic-replay 的记录来源 run 目录；按 task_id 推导 <run-dir>/tasks/<task_id>/workflow_record.json",
    ),
    template_pattern: str = typer.Option(
        DEFAULT_TEMPLATE_PATTERN,
        "--template-pattern",
        help="template 模式使用的 pattern 模板",
    ),
    e2e_round_trip: bool = typer.Option(
        False,
        "--e2e-round-trip",
        help="跑完后自动用 dynamic-replay 重放本轮的 workflow_record，做 record→replay 可比性断言",
    ),
):
    """运行本地 Coding Agent benchmark"""
    _setup_logging()
    if workflow_mode is not None and workflow_mode not in WORKFLOW_MODES:
        raise typer.BadParameter(
            f"--workflow-mode 必须是 {'/'.join(WORKFLOW_MODES)} 之一"
        )
    workflow_record_dir = _resolve_workflow_record_dir(
        workflow_mode=workflow_mode,
        workflow_record=workflow_record,
        agent=agent,
    )
    if repeat > 5:
        raise typer.BadParameter("--repeat 最大 5（N>=3 才有 pass^k 意义）")
    if 1 < repeat < 3:
        typer.echo("Warning: --repeat < 3 时 pass^k 无统计意义", err=True)
    if no_cap and budget_cap is not None:
        raise typer.BadParameter("--no-cap 与 --budget-cap 不能同时指定")
    if budget_cap is not None and budget_cap < 0:
        raise typer.BadParameter("--budget-cap 不能为负数")
    # Effective cap: None = no cap (default / --budget-cap 0 / --no-cap).
    effective_cap = (
        None
        if no_cap or budget_cap is None or budget_cap == 0
        else budget_cap
    )
    effective_seeds = seeds if seeds is not None else list(range(repeat))
    if len(effective_seeds) != repeat:
        raise typer.BadParameter(
            f"--seeds 数量（{len(effective_seeds)}）必须等于 --repeat（{repeat}）"
        )
    runner = _build_benchmark_runner(
        agent=agent,
        source_repo=source_repo,
        runs_dir=runs_dir,
        config_path=config_path,
        mode=mode,
        parallel=parallel,
        timeout_seconds=timeout_seconds,
        provider=provider,
        model=model,
        max_iterations=max_iterations,
        shell_command=shell_command,
        fake_edit_file=fake_edit_file,
        fake_old_string=fake_old_string,
        fake_new_string=fake_new_string,
        keep_worktrees=keep_worktrees,
        clone_cache_dir=clone_cache_dir,
        temperature=temperature,
        model_version=model_version,
        workflow_mode=workflow_mode,
        workflow_record_dir=workflow_record_dir,
        template_pattern=template_pattern,
    )

    if preflight_flag:
        code, message = runner.preflight()
        typer.echo(message)
        raise typer.Exit(code)

    if repeat == 1:
        metadata = asyncio.run(runner.run_all(tasks_dir, seed=effective_seeds[0]))
        run_path = runs_dir / metadata.run_id
        if e2e_round_trip and workflow_mode == "dynamic-record":
            _run_e2e_round_trip(
                agent=agent,
                source_repo=source_repo,
                tasks_dir=tasks_dir,
                run_path=run_path,
                runs_dir=runs_dir,
                config_path=config_path,
                mode=mode,
                parallel=parallel,
                timeout_seconds=timeout_seconds,
                provider=provider,
                model=model,
                max_iterations=max_iterations,
                keep_worktrees=keep_worktrees,
                clone_cache_dir=clone_cache_dir,
                temperature=temperature,
                model_version=model_version,
                template_pattern=template_pattern,
            )
        if effective_cap is not None:
            cost = _round_cost(run_path, model or "")
            if cost > effective_cap:
                metadata.truncated = True
                metadata.write_json(run_path / "run.json")
                typer.echo(
                    f"  预算超限：round {metadata.run_id} 成本 ${cost:.4f} > cap "
                    f"${effective_cap:.4f}，该轮标 truncated"
                )
        typer.echo(f"Benchmark run: {run_path}")
        typer.echo(
            f"Tasks: {metadata.task_count} | passed: {metadata.passed} | "
            f"warnings: {metadata.warnings} | unsupported: {metadata.unsupported} | failed: {metadata.failed}"
        )
        return

    # Repeat > 1: run N rounds (each with its own run_id), then aggregate into
    # an evaluation report. Backward compatible: single run keeps old behavior.
    # Budget cap (C3): per-round check — when a round's cost exceeds the cap,
    # that round is marked ``truncated`` and the remaining rounds are skipped.
    from datetime import datetime, timezone

    from benchmarks.models import TaskResult
    from benchmarks.report import AggregateRun, collect_run_results, render_report

    base_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    round_run_ids = [f"{base_ts}-r{i + 1}" for i in range(repeat)]

    async def _run_rounds_with_budget() -> list:
        meta_list = []
        for rid, s in zip(round_run_ids, effective_seeds):
            meta = await runner.run_all(tasks_dir, run_id=rid, seed=s)
            if effective_cap is not None:
                cost = _round_cost(runs_dir / rid, model or "")
                if cost > effective_cap:
                    meta.truncated = True
                    meta.write_json(runs_dir / rid / "run.json")
                    meta_list.append(meta)
                    typer.echo(
                        f"  预算超限：round {rid} 成本 ${cost:.4f} > cap "
                        f"${effective_cap:.4f}，该轮标 truncated，停止剩余轮次"
                    )
                    break
            meta_list.append(meta)
        return meta_list

    rounds_meta = asyncio.run(_run_rounds_with_budget())

    round_results: list[list[TaskResult]] = []
    for round_index, metadata in enumerate(rounds_meta):
        collected = collect_run_results(runs_dir / metadata.run_id)
        for result in collected:
            result.run_round = round_index
        round_results.append(collected)

    aggregated = AggregateRun(
        agent=agent,
        model=model or "",
        repeat=repeat,
        results=[r for rr in round_results for r in rr],
        run_ids=[m.run_id for m in rounds_meta],
        metadata=rounds_meta,
        run_dirs=[runs_dir / m.run_id for m in rounds_meta],
        manifest=_load_manifest(tasks_dir),
    )
    report_path = runs_dir / "evaluation-report.md"
    runs_dir.mkdir(parents=True, exist_ok=True)
    report_path.write_text(render_report(aggregated), errors="replace", encoding="utf-8")
    typer.echo(f"Repeated {repeat} runs aggregated -> {report_path}")
    for metadata in rounds_meta:
        typer.echo(
            f"  run {metadata.run_id}: passed {metadata.passed} | "
            f"warnings {metadata.warnings} | unsupported {metadata.unsupported} | failed {metadata.failed}"
        )


@app.command("benchmark-annotate")
def benchmark_annotate(
    run_dir: Path = typer.Argument(..., help="run 目录（含 tasks/<task-id>/result.json）"),
    task_id: str = typer.Argument(..., help="要标注的任务 id"),
    owner: str = typer.Option(
        ..., "--owner", help="fault_owner 标注：agent / task / environment / unknown"
    ),
):
    """标注失败归因 fault_owner 到指定任务的 result.json（C2 evaluation-metrics）"""
    import json

    from benchmarks.statistics import FAULT_OWNERS

    if owner not in FAULT_OWNERS:
        raise typer.BadParameter(f"--owner 必须是 {'/'.join(FAULT_OWNERS)} 之一")
    result_path = (run_dir / "tasks" / task_id / "result.json").resolve()
    tasks_root = (run_dir / "tasks").resolve()
    if not result_path.is_relative_to(tasks_root):
        raise typer.BadParameter(f"task_id 越出 tasks 目录: {task_id}")
    if not result_path.exists():
        raise typer.BadParameter(f"未找到 result.json: {result_path}")
    data = json.loads(result_path.read_text(encoding="utf-8"))
    data["fault_owner"] = owner
    result_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", errors="replace", encoding="utf-8"
    )
    typer.echo(f"annotated {task_id}: fault_owner={owner}")


def _load_manifest(tasks_dir: Path) -> dict | None:
    """Load ``tasks_dir/manifest.json`` for disclosure rendering, if present."""
    import json as _json

    manifest_path = Path(tasks_dir) / "manifest.json"
    if not manifest_path.exists():
        return None
    try:
        return _json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _round_cost(run_dir: Path, model: str) -> float:
    """Total LLM token cost of one round (cache-aware), for budget caps."""
    from agent.cost_tracker import compute_cost_cached
    from benchmarks.report import collect_run_results

    total = 0.0
    for result in collect_run_results(run_dir):
        estimate = compute_cost_cached(
            result.model or model,
            input_tokens=result.input_tokens or 0,
            cache_read_tokens=result.cache_read_tokens or 0,
            cache_write_tokens=result.cache_write_tokens or 0,
            output_tokens=result.output_tokens or 0,
        )
        total += estimate.cost
    return total


def _resolve_workflow_record_dir(
    *,
    workflow_mode: Optional[str],
    workflow_record: Optional[Path],
    agent: str,
) -> Optional[Path]:
    """Where ``dynamic-replay`` reads its records from (grill Q8 修订).

    ``--workflow-record`` takes a **run directory**, not a file path: the record
    is per-task, so one path cannot serve N tasks. ``dynamic-record`` with
    ``--e2e-round-trip`` reuses the just-written run as its own source.
    """
    if workflow_mode is None:
        return None
    # 三个模式都只对 asterwynd 有意义：fake/shell/claude 三个 runner 不构造
    # SubAgentManager，workflow 根本不会被驱动。不拦的话它们会**静默**跑成一次
    # 普通单 agent benchmark（result.json 里一个 workflow 字段都没有），用户以为
    # 编排测过了、其实没有任何编排数据。
    if agent != "asterwynd":
        raise typer.BadParameter(
            "--workflow-mode 只支持 --agent asterwynd（fake/shell/claude 不建编排）"
        )
    if workflow_mode != "dynamic-replay":
        return None
    if workflow_record is None:
        raise typer.BadParameter(
            "--workflow-mode dynamic-replay 需要 --workflow-record <run-dir>"
        )
    record_dir = Path(workflow_record).expanduser().resolve()
    if not record_dir.is_dir():
        raise typer.BadParameter(f"--workflow-record 不是目录: {record_dir}")
    return record_dir


def _run_e2e_round_trip(
    *,
    agent: str,
    source_repo: Path,
    tasks_dir: Path,
    run_path: Path,
    runs_dir: Path,
    config_path: Optional[Path],
    mode: Optional[str],
    parallel: Optional[int],
    timeout_seconds: Optional[int],
    provider: str,
    model: Optional[str],
    max_iterations: Optional[int],
    keep_worktrees: bool,
    clone_cache_dir: Optional[Path],
    temperature: Optional[float],
    model_version: Optional[str],
    template_pattern: str,
) -> None:
    """record → replay round-trip (C5 D6/5.1): replay the run we just recorded.

    The replay uses the same runner configuration but ``dynamic-replay`` mode
    and the record run as its source, so ``spec_hash`` can be asserted equal.
    """
    replay_runner = _build_benchmark_runner(
        agent=agent,
        source_repo=source_repo,
        runs_dir=runs_dir,
        config_path=config_path,
        mode=mode,
        parallel=parallel,
        timeout_seconds=timeout_seconds,
        provider=provider,
        model=model,
        max_iterations=max_iterations,
        shell_command=None,
        fake_edit_file=None,
        fake_old_string=None,
        fake_new_string=None,
        keep_worktrees=keep_worktrees,
        clone_cache_dir=clone_cache_dir,
        temperature=temperature,
        model_version=model_version,
        workflow_mode="dynamic-replay",
        workflow_record_dir=run_path,
        template_pattern=template_pattern,
    )
    metadata = asyncio.run(
        replay_runner.run_all(tasks_dir, run_id=f"{run_path.name}-replay")
    )
    replay_path = runs_dir / metadata.run_id
    typer.echo(f"E2E replay run: {replay_path}")
    failures = _check_e2e_assertions(run_path, replay_path)
    if failures:
        typer.echo("E2E record→replay 可比性断言未全部通过：", err=True)
        for failure in failures:
            typer.echo(f"  {failure}", err=True)


def _check_e2e_assertions(record_path: Path, replay_path: Path) -> list[str]:
    """Assert ``spec_hash`` equality per task between record and replay (Q6)."""
    import json as _json

    failures: list[str] = []
    record_tasks = record_path / "tasks"
    for task_dir in sorted(record_tasks.iterdir()):
        record_file = task_dir / "workflow_record.json"
        replay_file = replay_path / "tasks" / task_dir.name / "result.json"
        if not record_file.exists() or not replay_file.exists():
            continue
        record = _json.loads(record_file.read_text(encoding="utf-8"))
        replay = _json.loads(replay_file.read_text(encoding="utf-8"))
        entries = record.get("workflows") or []
        if not entries:
            continue
        expected = entries[0].get("workflow_spec_hash")
        actual = replay.get("workflow_spec_hash")
        if expected != actual:
            failures.append(
                f"{task_dir.name}: workflow_spec_hash {expected!r} != {actual!r}"
            )
    return failures


def _build_benchmark_runner(
    *,
    agent: str,
    source_repo: Path,
    runs_dir: Path,
    config_path: Optional[Path],
    mode: Optional[str],
    parallel: Optional[int],
    timeout_seconds: Optional[int],
    provider: str,
    model: Optional[str],
    max_iterations: Optional[int],
    shell_command: Optional[str],
    fake_edit_file: Optional[str],
    fake_old_string: Optional[str],
    fake_new_string: Optional[str],
    keep_worktrees: bool,
    clone_cache_dir: Optional[Path],
    temperature: Optional[float] = None,
    model_version: Optional[str] = None,
    workflow_mode: Optional[str] = None,
    workflow_record_dir: Optional[Path] = None,
    template_pattern: str = "orchestrator-worker",
) -> "BenchmarkRunner":
    """Build a configured BenchmarkRunner shared by ``benchmark`` and ``benchmark-gate``.

    Loads CLI config, resolves the runner implementation for ``agent``, applies
    the dynamic parallel guardrail, and assembles the BenchmarkRunner. Shared so
    the two commands cannot drift on runner construction semantics.
    """
    from benchmarks.agent_runner import (
        AsterwyndRunner,
        ClaudeCodeRunner,
        FakeAgentRunner,
        ShellCommandRunner,
    )
    from benchmarks.runner import BenchmarkRunner

    config = _load_cli_config(
        config_path,
        mode=mode,
        benchmark_parallel=parallel,
        benchmark_timeout_seconds=timeout_seconds,
    )
    normalized_mode = config.agent.default_mode.value
    if agent == "fake":
        runner_impl = FakeAgentRunner(
            edit_file=fake_edit_file,
            old_string=fake_old_string,
            new_string=fake_new_string,
        )
    elif agent == "shell":
        if not shell_command:
            typer.echo("Error: --shell-command is required for --agent shell", err=True)
            raise SystemExit(1)
        runner_impl = ShellCommandRunner(shell_command)
    elif agent == "claude":
        runner_impl = ClaudeCodeRunner(timeout_seconds=config.benchmark.timeout_seconds)
    elif agent == "asterwynd":
        llm = build_llm(provider, model, config=config)
        runner_impl = AsterwyndRunner(
            llm=llm,
            model=getattr(llm, "model", model or ""),
            max_iterations=max_iterations,
            mode=normalized_mode,
            config=config,
            timeout_seconds=config.benchmark.timeout_seconds,
            workflow_mode=workflow_mode,
            workflow_record=workflow_record_dir,
            template_pattern=template_pattern,
            temperature=temperature,
        )
    else:
        typer.echo("Error: --agent must be fake, shell, asterwynd, or claude", err=True)
        raise SystemExit(1)

    # Dynamic resource guardrail: an explicit --parallel or a configured
    # benchmark.parallel (yaml/env) always wins. Only when parallel is unset
    # everywhere do we derive a safe concurrency from the machine.
    if config.benchmark.parallel_explicit:
        parallel_effective = config.benchmark.parallel
    else:
        from benchmarks.resources import suggest_parallel_default

        parallel_effective = suggest_parallel_default()

    return BenchmarkRunner(
        agent_runner=runner_impl,
        source_repo=source_repo,
        runs_dir=runs_dir,
        agent_name=agent,
        model=model or "",
        mode=normalized_mode,
        parallel=parallel_effective,
        keep_worktrees=keep_worktrees,
        clone_cache_dir=clone_cache_dir,
        temperature=temperature,
        model_version=model_version,
        provider=provider,
        max_iterations=max_iterations,
        timeout_seconds=config.benchmark.timeout_seconds,
        workflow_mode=workflow_mode,
        workflow_record_dir=workflow_record_dir,
    )


@app.command()
def benchmark_gate(
    tasks_dir: Path = typer.Argument(
        Path("benchmarks/tasks/gate-smoke"),
        help="包含 benchmark task 子目录的目录（默认 gate-smoke）",
    ),
    baseline: Path = typer.Option(
        Path("benchmarks/baseline.json"),
        "--baseline",
        help="基线 JSON 路径",
    ),
    require_baseline: bool = typer.Option(
        False, "--require-baseline", help="缺失基线时失败退出（门禁强制模式）"
    ),
    update_baseline: bool = typer.Option(
        False, "--update-baseline", help="将本次运行结果写入基线（显式确认覆盖）"
    ),
    success_rate_drop: float = typer.Option(
        0.05, "--success-rate-drop", help="成功率绝对下降阈值（百分点，默认 0.05）"
    ),
    p95_regression_frac: float = typer.Option(
        0.05, "--p95-regression-frac", help="P95 相对上升阈值（默认 0.05）"
    ),
    skip_p95: bool = typer.Option(
        False,
        "--skip-p95",
        help="跳过 P95 延迟检查（近零 IO 确定性任务集墙钟受环境主导，p95 不可靠）",
    ),
    agent: str = typer.Option("fake", "--agent", help="Runner（门禁默认 fake，确定性基础设施回归）"),
    source_repo: Path = typer.Option(Path("."), "--source-repo", help="被测 git repo"),
    runs_dir: Path = typer.Option(Path("benchmarks/runs"), "--runs-dir", help="benchmark 输出目录"),
    provider: str = typer.Option(
        os.environ.get("ASTERWYND_PROVIDER", "openai"), "--provider", help="Asterwynd LLM provider"
    ),
    model: Optional[str] = typer.Option(None, "--model", help="Asterwynd 模型"),
    max_iterations: Optional[int] = typer.Option(None, "--max-iterations", help="最大迭代次数（不指定则无上限）"),
    mode: Optional[str] = typer.Option(None, "--mode", help="Agent mode: build / read_only / plan / bypass"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml 配置文件路径"),
    parallel: Optional[int] = typer.Option(None, "--parallel", help="benchmark 并发任务数"),
    timeout_seconds: Optional[int] = typer.Option(None, "--timeout-seconds", help="外部 agent 超时时间"),
    shell_command: Optional[str] = typer.Option(None, "--shell-command", help="shell runner 命令"),
    fake_edit_file: Optional[str] = typer.Option(None, "--fake-edit-file", help="fake runner 修改文件"),
    fake_old_string: Optional[str] = typer.Option(None, "--fake-old-string", help="fake runner old string"),
    fake_new_string: Optional[str] = typer.Option(None, "--fake-new-string", help="fake runner new string"),
    keep_worktrees: bool = typer.Option(False, "--keep-worktrees", help="保留任务 worktree 便于调试"),
    clone_cache_dir: Optional[Path] = typer.Option(None, "--clone-cache-dir", help="外部仓库裸克隆缓存目录"),
):
    """运行 benchmark 并与基线对比：成功率下降 >5pp 或 P95 相对劣化 >5% 返回非零。

    ``--update-baseline`` 显式确认覆盖基线；``--require-baseline`` 使缺失基线时失败退出。
    ``--skip-p95`` 跳过 P95 检查（用于近零 IO 确定性任务集）。门禁为确定性基础设施回归
    守护（默认 fake agent），不引入真实 LLM 成本。
    """
    _setup_logging()
    from benchmarks.gate import (
        build_baseline,
        compare,
        compute_run_metrics_from_dir,
        load_baseline,
        write_baseline,
    )
    from benchmarks.report import collect_run_results

    runner = _build_benchmark_runner(
        agent=agent,
        source_repo=source_repo,
        runs_dir=runs_dir,
        config_path=config_path,
        mode=mode,
        parallel=parallel,
        timeout_seconds=timeout_seconds,
        provider=provider,
        model=model,
        max_iterations=max_iterations,
        shell_command=shell_command,
        fake_edit_file=fake_edit_file,
        fake_old_string=fake_old_string,
        fake_new_string=fake_new_string,
        keep_worktrees=keep_worktrees,
        clone_cache_dir=clone_cache_dir,
    )

    metadata = asyncio.run(runner.run_all(tasks_dir))
    run_path = runs_dir / metadata.run_id
    metrics = compute_run_metrics_from_dir(run_path)

    if metrics["total_tasks"] == 0:
        typer.echo("Error: no benchmark tasks produced results", err=True)
        raise SystemExit(2)

    existing = load_baseline(baseline)

    if update_baseline:
        # 0-task runs must not write an empty baseline (grill Decision 20).
        results = collect_run_results(run_path)
        per_task = {
            r.task_id: {"status": r.status, "duration_seconds": r.duration_seconds}
            for r in results
        }
        data = build_baseline(
            task_set=tasks_dir.name,
            agent=agent,
            model=model or "",
            metrics={
                "success_rate": metrics["success_rate"],
                "p95_latency_s": metrics["p95_latency_s"],
            },
            per_task=per_task,
        )
        if existing is not None:
            verdict = compare(
                existing,
                metrics,
                success_rate_drop=success_rate_drop,
                p95_regression_frac=p95_regression_frac,
                check_p95=not skip_p95,
            )
            if not verdict.ok:
                typer.echo(
                    "Warning: current run degrades vs existing baseline; "
                    "--update-baseline overrides it.",
                    err=True,
                )
                typer.echo(verdict.report())
        write_baseline(data, baseline)
        typer.echo(f"Baseline updated: {baseline}")
        typer.echo(
            f"  success_rate={metrics['success_rate']:.4f} "
            f"p95_latency_s={metrics['p95_latency_s']:.4f} "
            f"tasks={metrics['total_tasks']}"
        )
        return

    if existing is None:
        if require_baseline:
            typer.echo(
                f"Error: baseline not found at {baseline} and --require-baseline set",
                err=True,
            )
            raise SystemExit(2)
        typer.echo(
            f"GATE SKIPPED: no baseline at {baseline} "
            "(pass --require-baseline to enforce)"
        )
        return

    verdict = compare(
        existing,
        metrics,
        success_rate_drop=success_rate_drop,
        p95_regression_frac=p95_regression_frac,
        check_p95=not skip_p95,
    )
    typer.echo(verdict.report())
    if not verdict.ok:
        raise SystemExit(2)


# ---------------------------------------------------------------------------
# Deliberation (issue #357 P1) — read-only discussion / conclusion formation
# ---------------------------------------------------------------------------

deliberate_app = typer.Typer(
    help="多 Agent 审议（只读快照 + 受信证据，不自动改代码/评论/合并 PR）"
)
app.add_typer(deliberate_app, name="deliberate")


def _build_deliberation_service(
    *,
    app_config: Optional[Path],
    workspace: Optional[str],
    state_root: Optional[str],
):
    from agent.deliberation.runtime.scope import build_scope_from_config
    from agent.deliberation.runtime.service import DeliberationService

    try:
        config = load_config(config_path=app_config)
    except ConfigError as exc:
        from agent.deliberation.runtime.errors import DeliberationError

        raise DeliberationError("invalid_config", str(exc), exit_code=2) from exc
    raw_ws = Path(workspace).expanduser() if workspace else Path.cwd()
    if not raw_ws.is_absolute():
        raw_ws = (Path.cwd() / raw_ws).resolve()
    if not raw_ws.exists() or not raw_ws.is_dir():
        from agent.deliberation.runtime.errors import DeliberationError

        raise DeliberationError(
            "workspace_not_found", f"workspace is not a directory: {raw_ws}", exit_code=2
        )
    scope = build_scope_from_config(
        config, workspace=raw_ws, state_root=state_root
    )
    return DeliberationService(scope=scope, config=config)


def _echo_deliberation_error(exc, *, as_json: bool = False) -> None:
    from agent.deliberation.runtime.cli_helpers import error_code_for_exception, format_error

    typer.echo(format_error(exc, as_json=as_json), err=True)
    raise typer.Exit(code=error_code_for_exception(exc))


@deliberate_app.command("list-profiles")
def deliberate_list_profiles(
    app_config: Optional[Path] = typer.Option(None, "--app-config", help="asterwynd 部署配置路径"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区（默认当前目录）"),
    state_root: Optional[str] = typer.Option(None, "--state-root", help="受管状态根（可选）"),
):
    """列出可用审议 profile（内置 + 部署 profile_dir）。"""
    import json as _json
    from agent.deliberation.runtime.errors import DeliberationError

    try:
        service = _build_deliberation_service(
            app_config=app_config, workspace=workspace, state_root=state_root
        )
        profiles = service.list_profiles()
    except DeliberationError as exc:
        _echo_deliberation_error(exc, as_json=False)
    typer.echo(_json.dumps({"profiles": profiles}, ensure_ascii=False, sort_keys=True, indent=2))


@deliberate_app.command("run")
def deliberate_run(
    config: Path = typer.Option(..., "--config", help="审议请求 YAML/JSON（profile + input + participants 等）"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅校验/预演，不调用模型、不落盘运行产物"),
    as_json: bool = typer.Option(False, "--json", help="输出机器可读 JSON"),
    app_config: Optional[Path] = typer.Option(None, "--app-config", help="asterwynd 部署配置路径"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区（默认当前目录，可相对路径）"),
    state_root: Optional[str] = typer.Option(None, "--state-root", help="受管状态根（覆盖部署默认）"),
    workflow_id: Optional[str] = typer.Option(None, "--workflow-id", help="受信调用方指定 workflow_id（测试/集成用）"),
):
    """启动一次审议并等待无模型结算；退出码 0/3/4/130 区分完整性，0 不表示审阅通过。"""
    import asyncio
    import json as _json
    from agent.deliberation.runtime.cli_helpers import (
        error_code_for_exception,
        exit_code_for_completeness,
        format_error,
    )
    from agent.deliberation.runtime.errors import DeliberationError
    from agent.deliberation.runtime.request import load_request_file

    try:
        service = _build_deliberation_service(
            app_config=app_config, workspace=workspace, state_root=state_root
        )
        # --config is a trusted local operator path; request-embedded
        # input.bundle remains confined to deployment input_roots.
        request = load_request_file(config)
        if dry_run:
            info = service.dry_run(request)
            typer.echo(
                _json.dumps(info, ensure_ascii=False, sort_keys=True, indent=2)
                if as_json
                else _json.dumps(info, ensure_ascii=False, sort_keys=True, indent=2)
            )
            raise typer.Exit(code=0)
        async def _run():
            handle = service.start(request, workflow_id=workflow_id)
            try:
                report_handle = await service.wait(handle.workflow_id)
            finally:
                await service.shutdown()
            return handle, report_handle

        handle, report_handle = asyncio.run(_run())
        try:
            detail = service.detail(report_handle.workflow_id)
        except Exception:  # noqa: BLE001
            detail = {}
        payload = dict(report_handle.to_dict())
        payload["deliberation_id"] = report_handle.workflow_id
        payload["denominators"] = detail.get("denominators")
        payload["accounting_status"] = detail.get("accounting_status")
        if as_json:
            typer.echo(_json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))
        else:
            typer.echo(
                f"deliberation {payload['workflow_id']} {payload['completeness']} "
                f"(workflow_status={payload['workflow_status']}) "
                f"denominators={payload.get('denominators')}"
            )
            typer.echo(f"report_ref: {payload.get('report_ref')}")
            typer.echo(f"manifest_ref: {payload.get('manifest_ref')}")
        code = exit_code_for_completeness(report_handle.completeness)
        raise typer.Exit(code=code)
    except DeliberationError as exc:
        _echo_deliberation_error(exc, as_json=as_json)
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        err = DeliberationError("internal_error", f"{type(exc).__name__}: {exc}", exit_code=4)
        _echo_deliberation_error(err, as_json=as_json)


@deliberate_app.command("show")
def deliberate_show(
    deliberation_id: str = typer.Argument(..., help="deliberation_id（一期等于 workflow_id）"),
    view: str = typer.Option("report", "--view", help="report|conclusions|conflicts|evidence|cost|trace|assertion"),
    section: Optional[str] = typer.Option(None, "--section", help="按 disposition/matter/来源层等筛选"),
    conclusion: Optional[str] = typer.Option(None, "--conclusion", help="按结论 ID 过滤"),
    evidence_id: Optional[str] = typer.Option(None, "--evidence", help="按证据 ID 过滤"),
    offset: int = typer.Option(0, "--offset", help="分页 offset"),
    limit: int = typer.Option(4000, "--limit", help="分页字符/条目上限"),
    format: str = typer.Option("json", "--format", help="json|markdown（markdown 仅 report view）"),
    app_config: Optional[Path] = typer.Option(None, "--app-config", help="asterwynd 部署配置路径"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区（默认当前目录）"),
    state_root: Optional[str] = typer.Option(None, "--state-root", help="受管状态根"),
):
    """读取落盘报告 / 证据 / 冲突 / trace / 成本（跨进程安全投影）。"""
    import json as _json
    from agent.deliberation.runtime.cli_helpers import exit_code_for_completeness
    from agent.deliberation.runtime.errors import DeliberationError
    from agent.deliberation.runtime.views import sanitize_external

    try:
        if format not in ("json", "markdown"):
            raise DeliberationError(
                "invalid_view_option", "--format must be json|markdown", exit_code=2
            )
        if format == "markdown" and view != "report":
            raise DeliberationError(
                "invalid_view_option", "--format markdown is only supported for --view report", exit_code=2
            )
        service = _build_deliberation_service(
            app_config=app_config, workspace=workspace, state_root=state_root
        )
        if format == "markdown" and view == "report":
            state = service.detail(deliberation_id)
            report_stored = service.store.read_artifact_json(deliberation_id, "delib.report")
            if not isinstance(report_stored, dict):
                raise DeliberationError(
                    "report_not_available",
                    f"delib.report.md is not available for {deliberation_id!r}",
                    exit_code=4,
                )
            from agent.deliberation.runtime.report_md import render_report_markdown
            from agent.deliberation.runtime.views import apply_report_revocations

            revocations = service.store.read_artifact_json(
                deliberation_id, "delib.group_revocations"
            )
            report_stored, _decisions = apply_report_revocations(
                report_stored,
                service.store.read_artifact_json(deliberation_id, "delib.decisions"),
                revocations,
            )
            text = render_report_markdown(
                sanitize_external(report_stored),
                decisions=None,
                accounting=report_stored.get("accounting_status"),
                workflow_status=state.get("workflow_status"),
            )
            typer.echo(text)
            completeness = state.get("completeness")
            raise typer.Exit(code=exit_code_for_completeness(completeness))
        if view == "report" and conclusion:
            # Report view with conclusion filter is not meaningful; guide to conclusions.
            raise DeliberationError(
                "invalid_view_option", "--conclusion requires --view conclusions|trace|assertion", exit_code=2
            )
        data = service.report_view(
            deliberation_id,
            view=view,
            offset=offset,
            limit=limit,
            section=section,
            conclusion_id=conclusion,
            evidence_id=evidence_id,
        )
        typer.echo(_json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2))
        state = service.detail(deliberation_id)
        completeness = state.get("completeness") if state.get("published") else state.get("status")
        raise typer.Exit(code=exit_code_for_completeness(completeness))
    except DeliberationError as exc:
        # If the deliberation exists but is running, show detail rather than a
        # raw error; still distinguish non-complete status with exit code 4.
        if exc.code == "not_terminal":
            try:
                detail = service.detail(deliberation_id)
                typer.echo(_json.dumps(detail, ensure_ascii=False, sort_keys=True, indent=2))
                raise typer.Exit(code=4)
            except typer.Exit:
                raise
            except Exception:  # noqa: BLE001
                pass
        _echo_deliberation_error(exc, as_json=(format == "json"))
    except typer.Exit:
        raise


@deliberate_app.command("revoke")
def deliberate_revoke(
    deliberation_id: str = typer.Argument(..., help="deliberation_id（一期等于 workflow_id）"),
    group_id: str = typer.Argument(..., help="可撤销 DisplayGroup id"),
    reason: Optional[str] = typer.Option(None, "--reason", help="撤销理由（仅展示层）"),
    as_json: bool = typer.Option(False, "--json", help="输出机器可读 JSON"),
    app_config: Optional[Path] = typer.Option(None, "--app-config", help="asterwynd 部署配置路径"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区（默认当前目录）"),
    state_root: Optional[str] = typer.Option(None, "--state-root", help="受管状态根"),
):
    """撤销一个可撤销展示分组（仅展示层，不改核验/结论/原件）。"""
    import json as _json
    from agent.deliberation.runtime.errors import DeliberationError

    try:
        service = _build_deliberation_service(
            app_config=app_config, workspace=workspace, state_root=state_root
        )
        result = service.revoke_group(deliberation_id, group_id, reason=reason)
        if as_json:
            typer.echo(_json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
        else:
            typer.echo(
                f"revoked group {result['group_id']} in deliberation {result['workflow_id']} "
                f"(display-only; verification unchanged)"
            )
        raise typer.Exit(code=0)
    except DeliberationError as exc:
        _echo_deliberation_error(exc, as_json=as_json)
    except typer.Exit:
        raise


@deliberate_app.command("replay")
def deliberate_replay(
    bundle: Path = typer.Option(..., "--bundle", help="冻结回放包 JSON（离线、无模型）"),
    out: Optional[Path] = typer.Option(None, "--out", help="派生报告输出路径（可选）"),
    format: str = typer.Option("json", "--format", help="json|markdown"),
    profile_dir: Optional[Path] = typer.Option(None, "--profile-dir", help="额外可信 profile 目录（用于自定义 profile 离线校验）"),
):
    """离线回放一个冻结 ReplayBundle；不补跑模型、不发布为原运行结果。"""
    import json as _json
    from agent.deliberation.runtime.cli_helpers import (
        exit_code_for_completeness,
        load_replay_bundle,
        replay_to_report,
        write_replay_output,
    )
    from agent.deliberation.runtime.errors import DeliberationError

    try:
        if format not in ("json", "markdown"):
            raise DeliberationError(
                "invalid_view_option", "--format must be json|markdown", exit_code=2
            )
        parsed = load_replay_bundle(bundle)
        report = replay_to_report(parsed, profile_dir=profile_dir)
        written = write_replay_output(report, out, format=format)
        if format == "markdown":
            from agent.deliberation.runtime.report_md import render_report_markdown
            from agent.deliberation.runtime.views import sanitize_external

            text = render_report_markdown(
                sanitize_external(report),
                decisions=None,
                accounting=report.get("accounting_status"),
            )
        else:
            text = _json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2)
        if out is None or written is None:
            typer.echo(text)
        else:
            typer.echo(
                _json.dumps(
                    {
                        "ok": True,
                        "out": written,
                        "completeness": report.get("completeness"),
                        "offline_replay": report.get("offline_replay"),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
        raise typer.Exit(code=exit_code_for_completeness(report.get("completeness")))
    except DeliberationError as exc:
        _echo_deliberation_error(exc, as_json=(format == "json"))
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        err = DeliberationError("internal_error", f"{type(exc).__name__}: {exc}", exit_code=4)
        _echo_deliberation_error(err, as_json=(format == "json"))


session_app = typer.Typer(help="会话管理")
app.add_typer(session_app, name="session")

supervisor_app = typer.Typer(help="Supervisor / Bot / Thread（Personal Agent v1）")
app.add_typer(supervisor_app, name="supervisor")


def _build_supervisor_service(
    *,
    config_path: Optional[Path],
    workspace: Optional[str],
    provider: str,
    model: Optional[str],
    need_llm: bool,
    require_triggers: bool = False,
    trigger_source: Optional[str] = None,
):
    """Construct a SupervisorService for CLI commands (lazy import)."""
    import json as _json

    from agent.supervisor.service import SupervisorService

    config = _load_cli_config(config_path)
    if not config.supervisor.enabled:
        typer.echo(
            "Error: supervisor is disabled; set supervisor.enabled: true in config",
            err=True,
        )
        raise SystemExit(1)
    if require_triggers and not config.triggers.enabled:
        typer.echo(
            "Error: triggers is disabled; set triggers.enabled: true in config",
            err=True,
        )
        raise SystemExit(1)
    if trigger_source is not None:
        known_sources = {
            source.id
            for source in config.triggers.sources
            if source.enabled and source.type in ("cron", "fs")
        }
        if trigger_source not in known_sources:
            typer.echo(
                f"Error: unknown trigger source: {trigger_source}",
                err=True,
            )
            raise SystemExit(1)
    workspace_root = _resolve_workspace(workspace) if workspace else Path.cwd().resolve()
    llm = build_llm(provider, model, config=config) if need_llm else None
    cost_ledger = CostLedger(
        daily_usd_limit=config.cost_budget.daily_usd,
        reserve_usd_per_call=config.cost_budget.reserve_usd_per_call,
        ledger_path=default_ledger_path(),
    )
    return SupervisorService(
        workspace_root=workspace_root,
        llm=llm,
        config=config,
        cost_ledger=cost_ledger,
    )


@supervisor_app.command("create-bot")
def supervisor_create_bot(
    name: str = typer.Option(..., "--name", help="Bot 显示名"),
    persona: str = typer.Option("", "--persona", help="Bot persona"),
    system_prompt: str = typer.Option("", "--system-prompt", help="Bot 系统提示"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区绝对路径"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="配置文件路径"),
):
    """创建持久 Bot 身份（id/name/persona/system prompt/home 记忆目录）。"""
    import json as _json

    service = _build_supervisor_service(
        config_path=config_path,
        workspace=workspace,
        provider="openai",
        model=None,
        need_llm=False,
    )
    bot = service.create_bot(name=name, persona=persona, system_prompt=system_prompt)
    typer.echo(_json.dumps({"bot": bot.to_dict(), "session_id": f"bot-{bot.id}"}, ensure_ascii=False))


@supervisor_app.command("bots")
def supervisor_bots(
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区绝对路径"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="配置文件路径"),
):
    """列出工作区内持久 Bot 身份。"""
    import json as _json

    service = _build_supervisor_service(
        config_path=config_path,
        workspace=workspace,
        provider="openai",
        model=None,
        need_llm=False,
    )
    typer.echo(_json.dumps({"bots": [b.to_dict() for b in service.list_bots()]}, ensure_ascii=False))


@supervisor_app.command("bot-chat")
def supervisor_bot_chat(
    bot_id: str = typer.Argument(..., help="Bot id"),
    message: str = typer.Argument(..., help="消息内容"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区绝对路径"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="配置文件路径"),
    provider: str = typer.Option(
        os.environ.get("ASTERWYND_PROVIDER", "openai"), "--provider", help="LLM 提供商"
    ),
    model: Optional[str] = typer.Option(None, "--model", help="模型"),
):
    """对 Bot 级持久会话发一轮消息（复用 SessionStore / 记忆 / ContextBuilder）。"""
    import asyncio as _asyncio
    import json as _json

    service = _build_supervisor_service(
        config_path=config_path,
        workspace=workspace,
        provider=provider,
        model=model,
        need_llm=True,
    )
    result = _asyncio.run(service.bot_chat(bot_id, message))
    typer.echo(_json.dumps(result, ensure_ascii=False))


@supervisor_app.command("send")
def supervisor_send(
    bot_id: str = typer.Argument(..., help="Bot id"),
    message: str = typer.Argument(..., help="任务内容"),
    thread_id: Optional[str] = typer.Option(None, "--thread", help="指定已有 Thread id（走 Fast Path）"),
    dedupe_key: Optional[str] = typer.Option(None, "--dedupe-key", help="(source, dedupe_key) 去重键"),
    source: str = typer.Option("user", "--source", help="消息来源 user/inbox/trigger/watchdog"),
    actor_run_id: Optional[str] = typer.Option(None, "--actor-run-id", help="自激抑制 run id"),
    wait: bool = typer.Option(True, "--wait/--no-wait", help="等待 Worker 完成并回读 Thread"),
    timeout_s: Optional[float] = typer.Option(None, "--timeout", help="等待超时秒数"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区绝对路径"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="配置文件路径"),
    provider: str = typer.Option(
        os.environ.get("ASTERWYND_PROVIDER", "openai"), "--provider", help="LLM 提供商"
    ),
    model: Optional[str] = typer.Option(None, "--model", help="模型"),
):
    """向 Bot 提交一条消息：Fast Path 或 Supervisor Router 建/复用 Thread 并派单 Worker。"""
    import asyncio as _asyncio
    import json as _json

    service = _build_supervisor_service(
        config_path=config_path,
        workspace=workspace,
        provider=provider,
        model=model,
        need_llm=True,
    )
    result = _asyncio.run(
        service.send_message(
            bot_id,
            message,
            source=source,
            thread_id=thread_id,
            dedupe_key=dedupe_key,
            actor_run_id=actor_run_id,
            wait=wait,
            timeout_s=timeout_s,
        )
    )
    typer.echo(_json.dumps(result, ensure_ascii=False))


@supervisor_app.command("threads")
def supervisor_threads(
    bot_id: Optional[str] = typer.Option(None, "--bot", help="按 Bot 过滤"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区绝对路径"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="配置文件路径"),
):
    """列出持久化 Thread 元数据。"""
    import json as _json

    service = _build_supervisor_service(
        config_path=config_path,
        workspace=workspace,
        provider="openai",
        model=None,
        need_llm=False,
    )
    typer.echo(_json.dumps(service.list_threads_payload(bot_id=bot_id), ensure_ascii=False))


@supervisor_app.command("thread-show")
def supervisor_thread_show(
    thread_id: str = typer.Argument(..., help="Thread id"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区绝对路径"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="配置文件路径"),
):
    """查看 Thread 元数据 + 有界日志（摘要/ref/trace 链接）。"""
    import json as _json

    service = _build_supervisor_service(
        config_path=config_path,
        workspace=workspace,
        provider="openai",
        model=None,
        need_llm=False,
    )
    try:
        payload = service.read_thread_payload(thread_id)
    except KeyError:
        typer.echo(f"Error: unknown thread: {thread_id}", err=True)
        raise SystemExit(1)
    typer.echo(_json.dumps(payload, ensure_ascii=False))


triggers_app = typer.Typer(help="只读 Trigger 源（cron/fs；非 daemon）")
supervisor_app.add_typer(triggers_app, name="triggers")


@triggers_app.command("list")
def supervisor_triggers_list(
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区绝对路径"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="配置文件路径"),
):
    """列出 triggers 配置（含未启用与保留源；不需要 LLM/不轮询源）。"""
    import json as _json

    from agent.triggers.runtime import describe_triggers_config

    config = _load_cli_config(config_path)
    if not config.supervisor.enabled:
        typer.echo(
            "Error: supervisor is disabled; set supervisor.enabled: true in config",
            err=True,
        )
        raise SystemExit(1)
    payload = describe_triggers_config(config.triggers)
    if workspace:
        payload["workspace"] = str(_resolve_workspace(workspace))
    typer.echo(_json.dumps(payload, ensure_ascii=False))


@triggers_app.command("run-once")
def supervisor_triggers_run_once(
    now: Optional[str] = typer.Option(
        None, "--now", help="注入时钟（epoch 秒或 ISO-8601，默认当前 UTC）"
    ),
    source: Optional[str] = typer.Option(None, "--source", help="只轮询指定 source id"),
    wait: bool = typer.Option(True, "--wait/--no-wait", help="等待 Worker 完成并回读"),
    timeout_s: Optional[float] = typer.Option(None, "--timeout", help="等待/运行超时秒数"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="工作区绝对路径"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="配置文件路径"),
    provider: str = typer.Option(
        os.environ.get("ASTERWYND_PROVIDER", "openai"), "--provider", help="LLM 提供商"
    ),
    model: Optional[str] = typer.Option(None, "--model", help="模型"),
):
    """执行一次只读 Trigger 轮询与事件派发（不启动常驻 daemon）。"""
    import asyncio as _asyncio
    import json as _json

    from agent.triggers.runtime import TriggerRuntime, coerce_timestamp

    try:
        timestamp = coerce_timestamp(now) if now is not None else None
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise SystemExit(1)
    service = _build_supervisor_service(
        config_path=config_path,
        workspace=workspace,
        provider=provider,
        model=model,
        need_llm=True,
        require_triggers=True,
        trigger_source=source,
    )
    runtime = TriggerRuntime(service)
    result = _asyncio.run(
        runtime.run_once(
            now=timestamp,
            source=source,
            wait=wait,
            timeout_s=timeout_s,
        )
    )
    typer.echo(_json.dumps(result, ensure_ascii=False))
    if result.get("status") == "error":
        raise SystemExit(1)


def _get_session_store(config: AsterwyndConfig | None = None,
                      workspace_root: Path | None = None) -> SessionStore:
    root = workspace_root or Path.cwd()
    return SessionStore(sessions_root=_sessions_root(root))


@session_app.command("list")
def session_list(
    json_output: bool = typer.Option(False, "--json", help="以 JSON 格式输出"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml 配置文件路径"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="主工作目录"),
):
    """列出可恢复的会话"""
    _setup_logging()
    _load_cli_config(config_path)
    wr = _resolve_workspace(workspace) if workspace else None
    store = _get_session_store(workspace_root=wr)
    # 内部会话（人设单聊 / 群内会话）SHALL NOT 以普通会话身份出现在 CLI 恢复
    # 列表里——它们与普通会话共用同一个 store（同一 workspace 的 sessions 目录）。
    sessions = visible_sessions(store.list_sessions())

    if not sessions:
        typer.echo("(no saved sessions)")
        return

    if json_output:
        import json
        typer.echo(json.dumps(sessions, ensure_ascii=False, indent=2))
        return

    # Table format
    header = f"{'SESSION_ID':<14} {'CREATED':<21} {'UPDATED':<21} {'MESSAGES':>8} {'MODE':<12}"
    typer.echo(header)
    typer.echo("-" * len(header))
    for s in sessions:
        sid = s["session_id"][:12]
        created = s.get("created_at", "")[:19]
        updated = s.get("updated_at", "")[:19]
        msg_count = s.get("messages", 0)
        mode = s.get("mode", "")
        typer.echo(f"{sid:<14} {created:<21} {updated:<21} {msg_count:>8} {mode:<12}")


@session_app.command("resume")
def session_resume(
    session_id: str = typer.Argument(..., help="要恢复的会话 ID"),
    model: Optional[str] = typer.Option(None, "--model", help="使用的模型"),
    provider: str = typer.Option(
        os.environ.get("ASTERWYND_PROVIDER", "openai"), "--provider", help="LLM 提供商"
    ),
    max_iterations: Optional[int] = typer.Option(None, "--max-iterations", help="最大迭代次数（不指定则无上限）"),
    system: Optional[str] = typer.Option(None, "--system", help="系统提示"),
    mode: Optional[str] = typer.Option(None, "--mode", help="Agent mode: build / read_only / plan / bypass"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml 配置文件路径"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="主工作目录"),
):
    """恢复会话并进入交互模式"""
    _setup_logging()
    wr = _resolve_workspace(workspace) if workspace else None
    config = _load_cli_config(config_path, mode=mode)
    normalized_mode = config.agent.default_mode.value

    snapshot = _load_resume_snapshot(session_id, config, workspace_root=wr)
    if snapshot is None:
        return

    typer.echo(f"Resuming session: {session_id}")
    typer.echo(f"  Mode: {snapshot.mode.value}")
    typer.echo(f"  Messages: {len(snapshot.messages)}")
    typer.echo(f"  Created: {snapshot.created_at[:19]}")
    typer.echo("")

    run_interactive(
        model,
        provider,
        max_iterations,
        system,
        initial_prompt=None,
        mode=normalized_mode,
        config=config,
        banner=False,
        resume_snapshot=snapshot,
        workspace_root=wr,
    )


@session_app.command("rm")
def session_rm(
    session_id: str = typer.Argument(..., help="要删除的会话 ID"),
    force: bool = typer.Option(False, "--force", "-f", help="跳过确认直接删除"),
    config_path: Optional[Path] = typer.Option(None, "--config", help="asterwynd.yaml 配置文件路径"),
    workspace: Optional[str] = typer.Option(None, "--workspace", help="主工作目录"),
):
    """删除会话"""
    _setup_logging()
    _load_cli_config(config_path)
    wr = _resolve_workspace(workspace) if workspace else None
    store = _get_session_store(workspace_root=wr)

    if not force:
        typer.echo(f"Are you sure you want to delete session '{session_id}'?")
        confirm = input("Type 'yes' to confirm: ")
        if confirm.strip().lower() != "yes":
            typer.echo("Cancelled.")
            return

    removed = store.remove(session_id)
    if removed:
        typer.echo(f"Session '{session_id}' removed.")
    else:
        typer.echo(f"Error: Session '{session_id}' not found.", err=True)
        raise SystemExit(1)


if __name__ == "__main__":
    app()
